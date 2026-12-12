"""Alarm control panel entity for FullStack Security."""

from __future__ import annotations

import json
import logging
from datetime import datetime, time, timedelta

from homeassistant.components.alarm_control_panel import (
    AlarmControlPanelEntity,
    AlarmControlPanelEntityFeature,
    AlarmControlPanelState,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_ENTITY_ID, STATE_ON
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from .const import (
    CONF_ARMED_LIGHT_COLOR,
    CONF_ARMING_DELAY,
    CONF_ARMING_FLASH,
    CONF_DISARMED_LIGHT_COLOR,
    CONF_DISARMED_LIGHTS_ON,
    CONF_BUTTON_DOUBLE,
    CONF_BUTTON_HOLD,
    CONF_BUTTON_SINGLE,
    CONF_BUTTON_TRIPLE,
    CONF_BUTTONS,
    CONF_CRITICAL_ALERTS,
    CONF_DEVICE_NAMES,
    CONF_DEVICE_ZONES,
    CONF_MQTT_BUTTONS,
    CONF_DOORS,
    CONF_ENTRY_DELAY,
    CONF_FLOOD,
    CONF_FLOOD_SIREN,
    CONF_HEALTH_BATTERY_THRESHOLD,
    CONF_HEALTH_CHECK_ENABLED,
    CONF_HEALTH_CHECK_DAYS,
    CONF_HEALTH_CHECK_TIMES,
    CONF_INSTANT_SENSORS,
    CONF_LIGHT_DURATION,
    CONF_LIGHT_MODE,
    CONF_LIGHTS,
    CONF_NOTIFY_ARM_DISARM,
    CONF_PREARM_CHECK_ENABLED,
    CONF_PREARM_CHECK_HOURS,
    CONF_PREARM_NOTIFY_ALL_CLEAR,
    CONF_PREARM_NOTIFY_SERVICES,
    CONF_SCHEDULES,
    CONF_SCHEDULES_ENABLED,
    CONF_SENSOR_DEBOUNCE,
    CONF_SIREN_DURATION,
    CONF_SIREN_TONE,
    CONF_SIREN_TONES,
    CONF_SIREN_VOLUME,
    CONF_SIRENS,
    CONF_STALE_HOURS,
    CONF_VIBRATION,
    DEFAULTS,
    DOMAIN,
    EVENT_FLOOD,
    EVENT_FORCE_ARM,
    EVENT_RUN_HEALTH_CHECK,
    EVENT_RUN_PREARM_CHECK,
    EVENT_SKIP_SCHEDULED_ARM,
    EVENT_TEST_LIGHTS,
    EVENT_TEST_SIREN,
    EVENT_TRIGGERED,
    EVENT_UNSKIP_SCHEDULED_ARM,
    NOTIFY_ACTION_DISARM,
    NOTIFY_ACTION_SILENCE,
    NOTIFY_TAG_ALARM,
    NOTIFY_TAG_HEALTH,
    NOTIFY_TAG_PREARM,
    PREARM_HOURS_MAX,
    PREARM_HOURS_MIN,
    WEEKDAYS,
    get_notify_services,
    get_prearm_notify_services,
    opt,
)
from .helpers import (
    async_clear_notification,
    async_notify_all,
    async_sirens_off,
    async_sirens_on,
    friendly_name,
)

_LOGGER = logging.getLogger(__name__)

RESTORABLE_STATES = {
    AlarmControlPanelState.ARMED_AWAY,
    AlarmControlPanelState.TRIGGERED,
}

MAX_HISTORY = 25

# How far ahead "the next scheduled arm" is searched, and how many upcoming
# days may be turned off at once.
SCHEDULE_LOOKAHEAD_DAYS = 7
MAX_SKIP_DATES = 14

# Many zigbee sirens auto-stop after their own internal duration no matter
# what we ask for, so while the alarm is triggered we re-send turn_on on this
# interval to keep them sounding.
SIREN_REFRESH_SECONDS = 3

# Half-period of the "arming in progress" indicator flash, in seconds.
# Zigbee bulbs can't reliably switch faster than about a second over the mesh,
# and many fade between states, so a rapid flash just blurs into a solid color.
# ~1s gives a clear, visible on/off blink most bulbs can actually keep up with.
ARMING_FLASH_SECONDS = 1.0


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the alarm panel from a config entry."""
    async_add_entities([FullStackSecurityAlarm(entry)])


def _classify_button_press(raw: str) -> str | None:
    """Map a zigbee2mqtt button action value to single/double/triple/hold."""
    value = (raw or "").lower()
    if not value or value in ("unknown", "unavailable", "none"):
        return None
    if "triple" in value:
        return "triple"
    if "double" in value:
        return "double"
    if "hold" in value or "long" in value:
        return "hold"
    if "single" in value or "press" in value or value in ("on", "click", "toggle"):
        return "single"
    return None


def _hex_to_rgb(color: str) -> list[int]:
    """Convert #rrggbb to [r, g, b]; falls back to red."""
    try:
        c = color.lstrip("#")
        return [int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)]
    except (ValueError, IndexError):
        return [255, 0, 0]


class FullStackSecurityAlarm(AlarmControlPanelEntity, RestoreEntity):
    """The armed/disarmed brain of the security system."""

    _attr_name = "FullStack Security"
    _attr_should_poll = False
    _attr_code_arm_required = False
    _attr_code_format = None
    _attr_supported_features = (
        AlarmControlPanelEntityFeature.ARM_AWAY | AlarmControlPanelEntityFeature.TRIGGER
    )
    _attr_icon = "mdi:shield-home"

    def __init__(self, entry: ConfigEntry) -> None:
        options = entry.options
        self._attr_unique_id = entry.entry_id
        self._attr_alarm_state = AlarmControlPanelState.DISARMED

        self._doors: list[str] = list(opt(options, CONF_DOORS))
        self._vibration: list[str] = list(opt(options, CONF_VIBRATION))
        self._flood: list[str] = list(opt(options, CONF_FLOOD))
        self._sirens: list[str] = list(opt(options, CONF_SIRENS))
        self._lights: list[str] = list(opt(options, CONF_LIGHTS))
        self._buttons: list[str] = list(opt(options, CONF_BUTTONS))
        self._mqtt_buttons: list[str] = list(opt(options, CONF_MQTT_BUTTONS))
        saved_names = opt(options, CONF_DEVICE_NAMES)
        self._device_names: dict[str, str] = (
            {
                entity_id: name
                for entity_id, name in saved_names.items()
                if isinstance(entity_id, str) and isinstance(name, str)
            }
            if isinstance(saved_names, dict)
            else {}
        )
        saved_zones = opt(options, CONF_DEVICE_ZONES)
        self._device_zones: dict[str, str] = (
            {
                entity_id: zone
                for entity_id, zone in saved_zones.items()
                if isinstance(entity_id, str) and isinstance(zone, str)
            }
            if isinstance(saved_zones, dict)
            else {}
        )

        self._arming_delay = int(opt(options, CONF_ARMING_DELAY))
        self._entry_delay = int(opt(options, CONF_ENTRY_DELAY))
        self._sensor_debounce = max(0, min(10, int(opt(options, CONF_SENSOR_DEBOUNCE))))
        self._siren_duration = int(opt(options, CONF_SIREN_DURATION))
        self._siren_tone = str(opt(options, CONF_SIREN_TONE))
        saved_siren_tones = opt(options, CONF_SIREN_TONES)
        self._siren_tones: dict[str, str] = (
            {
                entity_id: tone
                for entity_id, tone in saved_siren_tones.items()
                if isinstance(entity_id, str) and isinstance(tone, str)
            }
            if isinstance(saved_siren_tones, dict)
            else {}
        )
        self._siren_volume = int(opt(options, CONF_SIREN_VOLUME))
        self._light_mode = str(opt(options, CONF_LIGHT_MODE))
        self._light_duration = int(opt(options, CONF_LIGHT_DURATION))
        self._armed_light_color = str(opt(options, CONF_ARMED_LIGHT_COLOR))
        self._arming_flash = bool(opt(options, CONF_ARMING_FLASH))
        self._disarmed_lights_on = bool(opt(options, CONF_DISARMED_LIGHTS_ON))
        self._disarmed_light_color = str(opt(options, CONF_DISARMED_LIGHT_COLOR))
        self._flood_siren = bool(opt(options, CONF_FLOOD_SIREN))
        self._notify_services = get_notify_services(options)
        self._notify_arm_disarm = bool(opt(options, CONF_NOTIFY_ARM_DISARM))
        self._critical_alerts = bool(opt(options, CONF_CRITICAL_ALERTS))
        self._button_actions = {
            "single": opt(options, CONF_BUTTON_SINGLE),
            "double": opt(options, CONF_BUTTON_DOUBLE),
            "triple": opt(options, CONF_BUTTON_TRIPLE),
            "hold": opt(options, CONF_BUTTON_HOLD),
        }
        self._schedules_enabled = bool(opt(options, CONF_SCHEDULES_ENABLED))
        schedules = opt(options, CONF_SCHEDULES)
        self._schedules: dict = schedules if isinstance(schedules, dict) else {}
        self._schedule_skip_dates: list[str] = []
        self._health_check_enabled = bool(opt(options, CONF_HEALTH_CHECK_ENABLED))
        self._health_check_days: list[str] = list(opt(options, CONF_HEALTH_CHECK_DAYS))
        self._health_check_times: list[str] = [
            t for t in (opt(options, CONF_HEALTH_CHECK_TIMES) or []) if isinstance(t, str) and t
        ]
        self._health_battery_threshold = int(opt(options, CONF_HEALTH_BATTERY_THRESHOLD))
        self._stale_hours = max(0, int(opt(options, CONF_STALE_HOURS)))
        raw_instant = opt(options, CONF_INSTANT_SENSORS)
        self._instant_sensors: list[str] = (
            [e for e in raw_instant if isinstance(e, str) and e]
            if isinstance(raw_instant, list)
            else []
        )
        self._prearm_check_enabled = bool(opt(options, CONF_PREARM_CHECK_ENABLED))
        self._prearm_check_hours = max(
            PREARM_HOURS_MIN,
            min(
                PREARM_HOURS_MAX,
                int(opt(options, CONF_PREARM_CHECK_HOURS) or 0)
                or DEFAULTS[CONF_PREARM_CHECK_HOURS],
            ),
        )
        # Raw picks drive the settings checkboxes; the effective list falls back
        # to the normal alert phones when nothing was picked.
        raw_prearm_notify = options.get(CONF_PREARM_NOTIFY_SERVICES)
        self._prearm_notify_picked: list[str] = (
            [s for s in raw_prearm_notify if isinstance(s, str) and s]
            if isinstance(raw_prearm_notify, list)
            else []
        )
        self._prearm_notify_services = get_prearm_notify_services(options)
        self._prearm_notify_all_clear = bool(opt(options, CONF_PREARM_NOTIFY_ALL_CLEAR))

        self._delay_ends_at = None
        self._delay_total = 0
        self._last_triggered_by: str | None = None
        self._timer_cancel = None
        self._siren_loop_cancel = None
        self._flash_loop_cancel = None
        self._light_timeout_cancel = None
        self._schedule_retry_cancel = None
        self._debounce_cancels: dict[str, object] = {}
        self._bypassed_sensors: set[str] = set()
        self._flash_on = False
        self._history: list[dict] = []
        # Sensors already reported offline this armed session (avoid spam).
        self._offline_notified: set[str] = set()
        # 24/7 critical devices (sirens / flood sensors) already reported offline.
        self._always_offline_notified: set[str] = set()
        # Secondary sensors already logged during the current TRIGGERED alarm.
        self._triggered_sensors: set[str] = set()

    # ------------------------------------------------------------------ setup

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()

        last = await self.async_get_last_state()
        if last:
            hist = last.attributes.get("history")
            if isinstance(hist, list):
                self._history = hist[-MAX_HISTORY:]
            skipped = last.attributes.get("schedule_skip_dates")
            if isinstance(skipped, list):
                self._schedule_skip_dates = sorted(
                    d for d in skipped if isinstance(d, str)
                )
            else:
                # v2.15.0 stored a single "skip today" date.
                legacy = last.attributes.get("schedule_skip_date")
                if isinstance(legacy, str):
                    self._schedule_skip_dates = [legacy]
            if last.state in [s.value for s in RESTORABLE_STATES]:
                self._attr_alarm_state = AlarmControlPanelState(last.state)
                last_by = last.attributes.get("last_triggered_by")
                if isinstance(last_by, str) and last_by:
                    self._last_triggered_by = last_by
                _LOGGER.info("Restored alarm state: %s", last.state)
                if last.state == AlarmControlPanelState.ARMED_AWAY.value:
                    # Re-apply the armed indicator lights after a restart.
                    self.hass.async_create_task(self._async_apply_indicator_lights(True))

        # If we came up disarmed and the disarmed indicator is enabled, set the
        # indicator lights to the disarmed color so they reflect reality.
        if (
            self._attr_alarm_state == AlarmControlPanelState.DISARMED
            and self._disarmed_lights_on
        ):
            self.hass.async_create_task(self._async_apply_indicator_lights(False))

        watched = list(dict.fromkeys(
            self._doors + self._vibration + self._buttons + self._flood + self._sirens
        ))
        if watched:
            self.async_on_remove(
                async_track_state_change_event(self.hass, watched, self._watched_changed)
            )

        # Log flood events from the flood monitor into the activity history.
        self.async_on_remove(
            self.hass.bus.async_listen(EVENT_FLOOD, self._flood_event)
        )

        # Manual "run health check now" trigger from the panel.
        self.async_on_remove(
            self.hass.bus.async_listen(EVENT_RUN_HEALTH_CHECK, self._health_check_event)
        )

        self.async_on_remove(
            self.hass.bus.async_listen(EVENT_RUN_PREARM_CHECK, self._prearm_check_event)
        )

        # The dashboard uses this to skip only today's scheduled arm without
        # changing the recurring weekly schedule.
        self.async_on_remove(
            self.hass.bus.async_listen(
                EVENT_SKIP_SCHEDULED_ARM, self._skip_scheduled_arm_event
            )
        )

        self.async_on_remove(
            self.hass.bus.async_listen(
                EVENT_UNSKIP_SCHEDULED_ARM, self._unskip_scheduled_arm_event
            )
        )

        self.async_on_remove(
            self.hass.bus.async_listen(EVENT_TEST_SIREN, self._test_siren_event)
        )

        self.async_on_remove(
            self.hass.bus.async_listen(EVENT_TEST_LIGHTS, self._test_lights_event)
        )

        self.async_on_remove(
            self.hass.bus.async_listen(EVENT_FORCE_ARM, self._force_arm_event)
        )

        # Buttons tapped on companion-app notifications (Disarm / Silence).
        self.async_on_remove(
            self.hass.bus.async_listen(
                "mobile_app_notification_action", self._notification_action
            )
        )

        # Minute tick drives the auto-arm schedule and the health check.
        self.async_on_remove(
            async_track_time_change(self.hass, self._minute_tick, second=0)
        )

        # Subscribe to zigbee2mqtt button topics directly. Many z2m buttons
        # (e.g. TS004F) only publish their presses to MQTT and never create an
        # HA entity, so watching state changes is not enough.
        if self._mqtt_buttons:
            self.hass.async_create_task(self._async_subscribe_mqtt_buttons())

    async def _async_subscribe_mqtt_buttons(self) -> None:
        """Subscribe to each configured z2m button MQTT topic."""
        try:
            from homeassistant.components import mqtt
        except ImportError:
            _LOGGER.error("MQTT integration unavailable; z2m buttons disabled")
            return
        try:
            if not await mqtt.async_wait_for_mqtt_client(self.hass):
                _LOGGER.error(
                    "MQTT client not connected; z2m buttons %s will not work",
                    self._mqtt_buttons,
                )
                return
        except Exception as err:  # noqa: BLE001 - never break setup over MQTT
            _LOGGER.error("Could not wait for MQTT client: %s", err)
            return

        for name in self._mqtt_buttons:
            topic = name if "/" in name else f"zigbee2mqtt/{name}"
            try:
                unsub = await mqtt.async_subscribe(
                    self.hass, topic, self._mqtt_button_message
                )
            except Exception as err:  # noqa: BLE001 - one bad topic must not kill the rest
                _LOGGER.error("Failed to subscribe to %s: %s", topic, err)
                continue
            self.async_on_remove(unsub)
            _LOGGER.info("Subscribed to z2m button topic %s", topic)

    @callback
    def _mqtt_button_message(self, msg) -> None:
        """Handle an incoming z2m button MQTT payload."""
        # Ignore retained messages so a stale action can't fire on (re)connect.
        if getattr(msg, "retain", False):
            return
        try:
            data = json.loads(msg.payload)
        except (ValueError, TypeError):
            return
        if not isinstance(data, dict):
            return
        action = data.get("action")
        if not action:
            return
        press = _classify_button_press(str(action))
        if press is None:
            _LOGGER.debug("MQTT button %s: unmapped action %s", msg.topic, action)
            return
        _LOGGER.debug("MQTT button %s: %s -> press %s", msg.topic, action, press)
        self._apply_button_press(press)

    async def async_will_remove_from_hass(self) -> None:
        self._cancel_timer()
        self._stop_siren_loop()
        self._stop_arming_flash()
        self._cancel_light_timeout()
        self._cancel_all_debounces()
        self._cancel_schedule_retry()

    def _cancel_all_debounces(self) -> None:
        for cancel in self._debounce_cancels.values():
            if callable(cancel):
                cancel()
        self._debounce_cancels.clear()

    def _cancel_debounce(self, entity_id: str) -> None:
        cancel = self._debounce_cancels.pop(entity_id, None)
        if callable(cancel):
            cancel()

    def _cancel_schedule_retry(self) -> None:
        if self._schedule_retry_cancel:
            self._schedule_retry_cancel()
            self._schedule_retry_cancel = None

    def _cancel_light_timeout(self) -> None:
        if self._light_timeout_cancel:
            self._light_timeout_cancel()
            self._light_timeout_cancel = None

    def _display_name(self, entity_id: str) -> str:
        """Return custom Security name, HA friendly name, or entity_id."""
        return friendly_name(self.hass, entity_id, self._device_names)

    # ------------------------------------------------------------ arming flash

    def _stop_arming_flash(self) -> None:
        if self._flash_loop_cancel:
            self._flash_loop_cancel()
            self._flash_loop_cancel = None

    def _start_arming_flash(self) -> None:
        """Flash the indicator bulbs (armed color / off) during the exit delay."""
        self._stop_arming_flash()
        if not self._lights:
            return
        _LOGGER.info(
            "Arming flash: blinking %s every %ss during exit delay",
            self._lights,
            ARMING_FLASH_SECONDS,
        )
        self._flash_on = False

        @callback
        def _tick(_now) -> None:
            if self._attr_alarm_state != AlarmControlPanelState.ARMING:
                self._stop_arming_flash()
                return
            self._flash_on = not self._flash_on
            if self._flash_on:
                data = {
                    ATTR_ENTITY_ID: self._lights,
                    "rgb_color": _hex_to_rgb(self._armed_light_color),
                    "transition": 0,
                }
                self.hass.async_create_task(
                    self.hass.services.async_call("light", "turn_on", data, blocking=False)
                )
            else:
                self.hass.async_create_task(
                    self.hass.services.async_call(
                        "light",
                        "turn_off",
                        {ATTR_ENTITY_ID: self._lights, "transition": 0},
                        blocking=False,
                    )
                )

        _tick(None)  # start immediately
        self._flash_loop_cancel = async_track_time_interval(
            self.hass, _tick, timedelta(seconds=ARMING_FLASH_SECONDS)
        )

    def _stop_siren_loop(self) -> None:
        if self._siren_loop_cancel:
            self._siren_loop_cancel()
            self._siren_loop_cancel = None

    def _start_siren_loop(self) -> None:
        """Keep the sirens sounding until duration elapses or we disarm.

        Zigbee sirens usually have their own internal auto-off, so a single
        turn_on is not enough - re-send it periodically.
        """
        self._stop_siren_loop()
        if not self._sirens:
            return
        until = (
            None
            if self._siren_duration <= 0
            else dt_util.utcnow() + timedelta(seconds=self._siren_duration)
        )

        @callback
        def _refresh(_now) -> None:
            if self._attr_alarm_state != AlarmControlPanelState.TRIGGERED:
                self._stop_siren_loop()
                return
            if until and dt_util.utcnow() >= until:
                self._stop_siren_loop()
                self.hass.async_create_task(async_sirens_off(self.hass, self._sirens))
                return
            self.hass.async_create_task(
                async_sirens_on(
                    self.hass, self._sirens, self._siren_tone,
                    self._siren_duration, self._siren_volume, self._siren_tones,
                )
            )

        self._siren_loop_cancel = async_track_time_interval(
            self.hass, _refresh, timedelta(seconds=SIREN_REFRESH_SECONDS)
        )

    def _cancel_timer(self) -> None:
        if self._timer_cancel:
            self._timer_cancel()
            self._timer_cancel = None
        self._delay_ends_at = None
        self._delay_total = 0

    # ---------------------------------------------------------------- history

    @callback
    def _log(self, icon: str, text: str) -> None:
        self._history.append(
            {"t": dt_util.utcnow().isoformat(), "i": icon, "m": text}
        )
        self._history = self._history[-MAX_HISTORY:]

    @callback
    def _flood_event(self, event) -> None:
        names = event.data.get("names", "flood sensor")
        self._log("water", f"Water leak detected by {names}")
        self.async_write_ha_state()

    # ------------------------------------------------------------- readiness

    def _blocking_sensors(self) -> tuple[list[str], list[str], list[str]]:
        """Return (open, dead, nodata) security sensors.

        Open and dead block arming. "unknown" (nodata) just means no report
        since the last restart - normal for zigbee2mqtt sensors without
        retained MQTT messages - so it is surfaced but does not block.
        """
        open_sensors: list[str] = []
        dead_sensors: list[str] = []
        nodata_sensors: list[str] = []
        for entity_id in self._doors + self._vibration:
            state = self.hass.states.get(entity_id)
            if state is None or state.state == "unavailable":
                dead_sensors.append(entity_id)
            elif state.state == "unknown":
                nodata_sensors.append(entity_id)
            elif state.state == STATE_ON:
                open_sensors.append(entity_id)
        return open_sensors, dead_sensors, nodata_sensors

    # ------------------------------------------------------------- attributes

    @property
    def extra_state_attributes(self):
        open_sensors, dead_sensors, nodata_sensors = self._blocking_sensors()
        return {
            "doors": self._doors,
            "vibration": self._vibration,
            "flood": self._flood,
            "sirens": self._sirens,
            "lights": self._lights,
            "buttons": self._buttons,
            "mqtt_buttons": self._mqtt_buttons,
            "device_names": self._device_names,
            "device_zones": self._device_zones,
            "arming_delay": self._arming_delay,
            "entry_delay": self._entry_delay,
            "sensor_debounce": self._sensor_debounce,
            "bypassed_sensors": sorted(self._bypassed_sensors),
            "siren_duration": self._siren_duration,
            "siren_tone": self._siren_tone,
            "siren_tones": self._siren_tones,
            "siren_volume": self._siren_volume,
            "light_mode": self._light_mode,
            "light_duration": self._light_duration,
            "armed_light_color": self._armed_light_color,
            "arming_flash": self._arming_flash,
            "disarmed_lights_on": self._disarmed_lights_on,
            "disarmed_light_color": self._disarmed_light_color,
            "flood_siren": self._flood_siren,
            "notify_services": self._notify_services,
            "notify_arm_disarm": self._notify_arm_disarm,
            "critical_alerts": self._critical_alerts,
            "button_single": self._button_actions["single"],
            "button_double": self._button_actions["double"],
            "button_triple": self._button_actions["triple"],
            "button_hold": self._button_actions["hold"],
            "schedules_enabled": self._schedules_enabled,
            "schedules": self._schedules,
            "schedule_skip_dates": self._schedule_skip_dates,
            "prearm_check_enabled": self._prearm_check_enabled,
            "prearm_check_hours": self._prearm_check_hours,
            "prearm_notify_services": self._prearm_notify_picked,
            "prearm_notify_all_clear": self._prearm_notify_all_clear,
            "health_check_enabled": self._health_check_enabled,
            "health_check_days": self._health_check_days,
            "health_check_times": self._health_check_times,
            "health_battery_threshold": self._health_battery_threshold,
            "stale_hours": self._stale_hours,
            "stale_sensors": self._stale_sensors(),
            "instant_sensors": self._instant_sensors,
            "open_sensors": open_sensors,
            "unavailable_sensors": dead_sensors,
            "nodata_sensors": nodata_sensors,
            "delay_ends_at": self._delay_ends_at.isoformat() if self._delay_ends_at else None,
            "delay_total": self._delay_total,
            "last_triggered_by": self._last_triggered_by,
            "history": self._history,
        }

    # ----------------------------------------------------------- sensor logic

    @callback
    def _watched_changed(self, event) -> None:
        entity_id = event.data.get("entity_id")
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        if new_state is None or old_state is None:
            # Ignore startup/registration churn so a HA restart can't arm or
            # trigger anything by itself.
            return

        if entity_id in self._buttons:
            self._handle_button(new_state)
            return

        # 24/7 offline monitoring for sirens and flood sensors (even when disarmed).
        is_always_monitored = entity_id in self._flood or entity_id in self._sirens
        is_security_sensor = entity_id in self._doors or entity_id in self._vibration
        if is_always_monitored and not is_security_sensor:
            if new_state.state == "unavailable" and old_state.state != "unavailable":
                self.async_write_ha_state()
                if entity_id not in self._always_offline_notified:
                    self._always_offline_notified.add(entity_id)
                    name = self._display_name(entity_id)
                    kind = "Siren" if entity_id in self._sirens else "Flood sensor"
                    _LOGGER.warning("%s %s went OFFLINE", kind, name)
                    self._log("alert", f"{kind} {name} went OFFLINE")
                    self.hass.async_create_task(
                        async_notify_all(
                            self.hass,
                            self._notify_services,
                            f"⚠️ {kind.upper()} OFFLINE",
                            f"{name} went offline — check power, battery, or Zigbee signal.",
                            critical=self._critical_alerts,
                        )
                    )
            elif old_state.state == "unavailable" and entity_id in self._always_offline_notified:
                self._always_offline_notified.discard(entity_id)
                name = self._display_name(entity_id)
                self._log("shield", f"{name} is back online")
                self.async_write_ha_state()
                self.hass.async_create_task(
                    async_notify_all(
                        self.hass,
                        self._notify_services,
                        "Security",
                        f"{name} is back online.",
                    )
                )
            return

        # A security sensor dropping offline while armed is either a dying
        # battery or someone interfering - alert immediately, once per sensor
        # per armed session, instead of waiting for the daily health check.
        armed_like = self._attr_alarm_state in (
            AlarmControlPanelState.ARMED_AWAY,
            AlarmControlPanelState.ARMING,
            AlarmControlPanelState.PENDING,
            AlarmControlPanelState.TRIGGERED,
        )
        if new_state.state == "unavailable" and old_state.state != "unavailable":
            self.async_write_ha_state()
            if armed_like and entity_id not in self._offline_notified:
                self._offline_notified.add(entity_id)
                name = self._display_name(entity_id)
                _LOGGER.warning("Sensor %s went OFFLINE while armed", name)
                self._log("alert", f"{name} went OFFLINE while armed")
                self.hass.async_create_task(
                    async_notify_all(
                        self.hass,
                        self._notify_services,
                        "⚠️ SENSOR OFFLINE",
                        f"{name} went offline while the system is armed - "
                        "possible dead battery or interference.",
                        critical=self._critical_alerts,
                    )
                )
            return
        if old_state.state == "unavailable" and entity_id in self._offline_notified:
            self._offline_notified.discard(entity_id)
            name = self._display_name(entity_id)
            self._log("shield", f"{name} is back online")
            self.hass.async_create_task(
                async_notify_all(
                    self.hass,
                    self._notify_services,
                    "Security",
                    f"{name} is back online.",
                )
            )
            # Fall through: if it came back reporting "open" while armed,
            # normal handling below must still start the entry delay.

        if new_state.state != STATE_ON:
            # Cancel any pending trigger debounce if the sensor closed in time.
            self._cancel_debounce(entity_id)
            # If this sensor was bypassed while open and is now closed, re-arm it!
            if (
                new_state.state == "off"
                and entity_id in self._bypassed_sensors
            ):
                self._bypassed_sensors.discard(entity_id)
                name = self._display_name(entity_id)
                _LOGGER.info("Bypassed sensor %s closed - re-armed", name)
                self._log("shield", f"{name} closed — now monitored")
            # A sensor closing never changes the alarm, but attributes should refresh.
            self.async_write_ha_state()
            return

        if entity_id in self._bypassed_sensors:
            # Still bypassed until it closes first.
            return

        state = self._attr_alarm_state
        if state == AlarmControlPanelState.ARMED_AWAY:
            if self._sensor_debounce > 0:
                if entity_id in self._debounce_cancels:
                    return
                _LOGGER.debug(
                    "Debouncing %s for %ss before triggering",
                    entity_id,
                    self._sensor_debounce,
                )

                @callback
                def _after_debounce(_now, eid=entity_id) -> None:
                    self._debounce_cancels.pop(eid, None)
                    if (
                        self._attr_alarm_state != AlarmControlPanelState.ARMED_AWAY
                        or eid in self._bypassed_sensors
                    ):
                        return
                    cur = self.hass.states.get(eid)
                    if not cur or cur.state != STATE_ON:
                        _LOGGER.debug("Debounce ignored brief blip on %s", eid)
                        return
                    if self._entry_delay > 0 and eid not in self._instant_sensors:
                        self._start_entry_delay(eid)
                    else:
                        self.hass.async_create_task(self._async_trigger(eid))

                self._debounce_cancels[entity_id] = async_call_later(
                    self.hass, self._sensor_debounce, _after_debounce
                )
            elif self._entry_delay > 0 and entity_id not in self._instant_sensors:
                self._start_entry_delay(entity_id)
            else:
                self.hass.async_create_task(self._async_trigger(entity_id))
        elif state == AlarmControlPanelState.TRIGGERED:
            if entity_id not in self._triggered_sensors:
                self._triggered_sensors.add(entity_id)
                name = self._display_name(entity_id)
                _LOGGER.warning("Additional sensor triggered while ALARM active: %s", name)
                self._log("alarm", f"Also triggered: {name}")
                self.async_write_ha_state()
                self.hass.async_create_task(
                    async_notify_all(
                        self.hass,
                        self._notify_services,
                        "🚨 ADDITIONAL SENSOR",
                        f"{name} also detected activity while the alarm is active.",
                        critical=self._critical_alerts,
                    )
                )
        elif state in (AlarmControlPanelState.DISARMED, AlarmControlPanelState.ARMING):
            self.async_write_ha_state()

    @callback
    def _handle_button(self, new_state) -> None:
        domain = new_state.entity_id.split(".", 1)[0]
        if domain in ("button", "input_button"):
            raw = new_state.state
            press = "single"
        elif domain == "event":
            raw = new_state.attributes.get("event_type", "")
            press = _classify_button_press(str(raw))
        else:
            raw = new_state.state
            press = _classify_button_press(str(raw))
        if press is None:
            return
        _LOGGER.debug("Button %s: %s -> press %s", new_state.entity_id, raw, press)
        self._apply_button_press(press)

    @callback
    def _notification_action(self, event) -> None:
        """Handle Disarm / Silence buttons tapped on a phone notification."""
        action = event.data.get("action")
        if action == NOTIFY_ACTION_DISARM:
            if self._attr_alarm_state != AlarmControlPanelState.DISARMED:
                self.hass.async_create_task(
                    self.async_alarm_disarm(source="Disarmed from phone notification")
                )
        elif action == NOTIFY_ACTION_SILENCE:
            if self._attr_alarm_state == AlarmControlPanelState.TRIGGERED:
                self._stop_siren_loop()
                self._log("alert", "Sirens silenced from phone")
                self.async_write_ha_state()
                self.hass.async_create_task(async_sirens_off(self.hass, self._sirens))

    @callback
    def _apply_button_press(self, press: str) -> None:
        """Run the configured arm/disarm/toggle action for a button press."""
        action = self._button_actions.get(press, "none")
        if action == "toggle":
            action = (
                "disarm"
                if self._attr_alarm_state != AlarmControlPanelState.DISARMED
                else "arm"
            )
        if action == "arm":
            self.hass.async_create_task(self.async_alarm_arm_away())
        elif action == "disarm":
            self.hass.async_create_task(self.async_alarm_disarm())

    # --------------------------------------------------------------- schedule

    @callback
    def _minute_tick(self, now) -> None:
        """Once-a-minute driver for the schedule and the health check."""
        local = dt_util.as_local(now)
        hhmm = local.strftime("%H:%M")
        today_str = WEEKDAYS[local.weekday()]
        self._schedule_tick(local, hhmm)
        self._prearm_tick(local)
        if self._health_check_enabled and today_str in self._health_check_days and hhmm in self._health_check_times:
            self.hass.async_create_task(self._async_run_health_check())

    @callback
    def _schedule_tick(self, local, hhmm: str) -> None:
        """Check the weekly schedule once a minute (local time)."""
        today_date = local.date().isoformat()
        # Skipped days only ever fall off the back of the list; a skip set for
        # a future date has to survive until that date arrives.
        upcoming_skips = [d for d in self._schedule_skip_dates if d >= today_date]
        if upcoming_skips != self._schedule_skip_dates:
            self._schedule_skip_dates = upcoming_skips
            self.async_write_ha_state()

        if not self._schedules_enabled or not self._schedules:
            return
        today = WEEKDAYS[local.weekday()]
        yesterday = WEEKDAYS[(local.weekday() - 1) % 7]

        def row(day):
            r = self._schedules.get(day)
            return r if isinstance(r, dict) and r.get("enabled") else None

        t = row(today)
        y = row(yesterday)

        # Arm at today's arm time.
        if t and t.get("arm") == hhmm:
            if (
                today_date not in self._schedule_skip_dates
                and self._attr_alarm_state == AlarmControlPanelState.DISARMED
            ):
                self._log("clock", "Auto-armed by schedule")
                self.hass.async_create_task(self.async_alarm_arm_away(auto=True))
            return

        # Disarm: same-day window (disarm > arm) fires today; overnight window
        # (disarm <= arm) fires the next day.
        disarm_now = False
        if t and t.get("disarm") == hhmm and t.get("disarm", "") > t.get("arm", ""):
            disarm_now = True
        if y and y.get("disarm") == hhmm and y.get("disarm", "") <= y.get("arm", ""):
            disarm_now = True

        if disarm_now and self._attr_alarm_state in (
            AlarmControlPanelState.ARMED_AWAY,
            AlarmControlPanelState.ARMING,
            AlarmControlPanelState.PENDING,
        ):
            self._log("clock", "Auto-disarmed by schedule")
            self.hass.async_create_task(self.async_alarm_disarm(auto=True))

    def _next_scheduled_arm(self, local: datetime) -> datetime | None:
        """The next enabled arm still ahead of `local` that is not skipped.

        Looks a full week ahead so a schedule with a single enabled day still
        resolves, and ignores days already skipped so pressing the button
        repeatedly walks forward instead of overwriting the previous skip.
        """
        if not self._schedules_enabled or not self._schedules:
            return None
        for offset in range(SCHEDULE_LOOKAHEAD_DAYS + 1):
            day_date = local.date() + timedelta(days=offset)
            arm_at = self._scheduled_arm_at(day_date)
            if arm_at is None or arm_at <= local:
                continue
            if day_date.isoformat() in self._schedule_skip_dates:
                continue
            return arm_at
        return None

    @callback
    def _skip_scheduled_arm_event(self, event) -> None:
        """Turn off alerts for one upcoming scheduled arm.

        The dashboard sends the date it is showing so what gets skipped is
        what the user was looking at; anything else (an automation, a stale
        page) falls back to whatever arm is genuinely next.
        """
        local = dt_util.as_local(dt_util.utcnow())
        requested = (event.data or {}).get("date") if event else None
        target: str | None = None

        if isinstance(requested, str):
            try:
                day = datetime.strptime(requested, "%Y-%m-%d").date()
            except ValueError:
                _LOGGER.warning("Ignoring malformed skip date %s", requested)
            else:
                # Only a real, still-upcoming arm day can be skipped.
                if day >= local.date() and self._scheduled_arm_at(day) is not None:
                    target = day.isoformat()
                else:
                    _LOGGER.debug("Skip date %s is not an upcoming arm day", day)

        if target is None:
            arm_at = self._next_scheduled_arm(local)
            if arm_at is None:
                _LOGGER.warning("Nothing to skip: no scheduled arm coming up")
                return
            target = arm_at.date().isoformat()

        if target in self._schedule_skip_dates:
            return
        self._schedule_skip_dates = sorted(self._schedule_skip_dates + [target])[
            :MAX_SKIP_DATES
        ]
        when = "today" if target == local.date().isoformat() else target
        self._log("clock", f"Alerts turned off for {when}")
        self.async_write_ha_state()

    @callback
    def _unskip_scheduled_arm_event(self, event) -> None:
        """Re-enable a previously skipped scheduled arm date (or clear all)."""
        requested = (event.data or {}).get("date") if event else None
        if isinstance(requested, str) and requested:
            if requested not in self._schedule_skip_dates:
                return
            self._schedule_skip_dates = [
                d for d in self._schedule_skip_dates if d != requested
            ]
            self._log("clock", f"Re-enabled scheduled arm for {requested}")
        else:
            if not self._schedule_skip_dates:
                return
            self._schedule_skip_dates = []
            self._log("clock", "Re-enabled all skipped scheduled arms")
        self.async_write_ha_state()

    @callback
    def _test_siren_event(self, _event) -> None:
        """Briefly test configured sirens for 2 seconds."""
        if not self._sirens:
            return
        self.hass.async_create_task(self._async_test_siren())

    async def _async_test_siren(self) -> None:
        _LOGGER.info("Testing sirens for 2s: %s", self._sirens)
        await async_sirens_on(
            self.hass,
            self._sirens,
            self._siren_tone,
            2,
            self._siren_volume,
            self._siren_tones,
        )

        @callback
        def _stop_test(_now) -> None:
            if self._attr_alarm_state != AlarmControlPanelState.TRIGGERED:
                self.hass.async_create_task(async_sirens_off(self.hass, self._sirens))

        async_call_later(self.hass, 2, _stop_test)

    @callback
    def _test_lights_event(self, _event) -> None:
        """Briefly preview the configured alarm light action for 3 seconds."""
        if not self._lights:
            return
        self.hass.async_create_task(self._async_test_lights())

    async def _async_test_lights(self) -> None:
        _LOGGER.info("Testing alarm lights for 3s: %s", self._lights)
        data: dict = {ATTR_ENTITY_ID: self._lights}
        if self._light_mode == "flash_long":
            data["flash"] = "long"
        elif self._light_mode == "flash_short":
            data["flash"] = "short"
        elif self._light_mode == "solid_red":
            data["color_name"] = "red"
        elif self._light_mode == "solid_white":
            data["color_name"] = "white"
        try:
            await self.hass.services.async_call("light", "turn_on", data, blocking=False)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Test light action failed (%s), plain turn_on", err)
            await self.hass.services.async_call(
                "light", "turn_on", {ATTR_ENTITY_ID: self._lights}, blocking=False
            )

        @callback
        def _restore_after_test(_now) -> None:
            if self._attr_alarm_state == AlarmControlPanelState.DISARMED:
                self.hass.async_create_task(self._async_apply_indicator_lights(False))
            elif self._attr_alarm_state == AlarmControlPanelState.ARMED_AWAY:
                self.hass.async_create_task(self._async_apply_indicator_lights(True))

        async_call_later(self.hass, 3, _restore_after_test)

    # --------------------------------------------------------- pre-arm check

    def _scheduled_arm_at(self, day_date) -> datetime | None:
        """The local datetime this date's schedule arms at, if it is enabled."""
        row = self._schedules.get(WEEKDAYS[day_date.weekday()])
        if not isinstance(row, dict) or not row.get("enabled"):
            return None
        raw = row.get("arm")
        if not isinstance(raw, str):
            return None
        try:
            hour, minute = (int(part) for part in raw.split(":", 1))
            return datetime.combine(
                day_date, time(hour, minute), tzinfo=dt_util.DEFAULT_TIME_ZONE
            )
        except (ValueError, TypeError):
            return None

    @callback
    def _prearm_tick(self, local) -> None:
        """Fire the pre-arm check the configured number of hours before arming.

        Today and tomorrow are both considered so that a lead time reaching
        back over midnight (e.g. arm 01:00 checked 3h earlier) still fires.
        """
        if not self._prearm_check_enabled or not self._schedules_enabled:
            return
        if not self._schedules:
            return
        # Already armed (or sounding) means the scheduled arm is a no-op, so
        # there is nothing to get ready for.
        if self._attr_alarm_state != AlarmControlPanelState.DISARMED:
            return

        lead = timedelta(hours=self._prearm_check_hours)
        for offset in (0, 1):
            day_date = local.date() + timedelta(days=offset)
            arm_at = self._scheduled_arm_at(day_date)
            if arm_at is None:
                continue
            if (arm_at - lead).strftime("%Y-%m-%d %H:%M") != local.strftime("%Y-%m-%d %H:%M"):
                continue
            # A day with alerts turned off gets no pre-arm warning either.
            if day_date.isoformat() in self._schedule_skip_dates:
                _LOGGER.debug("Pre-arm check skipped: %s is turned off", day_date)
                continue
            self.hass.async_create_task(self._async_run_prearm_check(arm_at))
            return

    @callback
    def _prearm_check_event(self, _event) -> None:
        self.hass.async_create_task(self._async_run_prearm_check(None, force=True))

    async def _async_run_prearm_check(
        self, arm_at: datetime | None, force: bool = False
    ) -> None:
        """Warn the chosen phones about anything that would spoil the arm.

        Open doors and offline/silent sensors are what actually block arming,
        so they lead; low batteries are included as they are the usual cause of
        a sensor going quiet later that night.
        """
        open_sensors, dead_sensors, nodata_sensors = self._blocking_sensors()
        low: list[tuple[str, float | None]] = []
        for entity_id in self._all_configured_entities():
            battery = self._battery_for(entity_id)
            is_low_flag = self._battery_low_for(entity_id)
            if (battery is not None and battery < self._health_battery_threshold) or is_low_flag:
                low.append((entity_id, battery))
        stale = self._stale_sensors()

        when = f" before arming at {arm_at.strftime('%H:%M')}" if arm_at else ""

        def names(items: list[str]) -> str:
            return ", ".join(self._display_name(e) for e in items)

        if not (open_sensors or dead_sensors or nodata_sensors or low or stale):
            _LOGGER.debug("Pre-arm check passed%s", when)
            self._log("clock", f"Pre-arm check passed{when}")
            self.async_write_ha_state()
            if force or self._prearm_notify_all_clear:
                await async_notify_all(
                    self.hass,
                    self._prearm_notify_services,
                    "✅ Pre-arm check",
                    f"Everything looks ready{when or ' to arm'}.",
                    tag=NOTIFY_TAG_PREARM,
                )
            return

        parts: list[str] = []
        if open_sensors:
            parts.append(f"Open: {names(open_sensors)}")
        if dead_sensors:
            parts.append(f"Offline: {names(dead_sensors)}")
        if nodata_sensors:
            parts.append(f"No recent report: {names(nodata_sensors)}")
        if stale:
            parts.append(f"Silent >{self._stale_hours}h: {names(stale)}")
        if low:
            parts.append(
                "Low battery: "
                + ", ".join(
                    f"{self._display_name(e)} ({b:.0f}%)" if b is not None else f"{self._display_name(e)} (low)"
                    for e, b in low
                )
            )
        message = " | ".join(parts)

        # Open or offline sensors actually refuse the arm; the rest is advisory.
        headline = (
            "⚠️ Arming will fail"
            if open_sensors or dead_sensors
            else "⚠️ Pre-arm check"
        )
        body = message if not when else f"{message} — fix{when}."
        _LOGGER.warning("Pre-arm check%s found problems: %s", when, message)
        self._log("alert", f"Pre-arm check{when}: {message}")
        self.async_write_ha_state()
        await async_notify_all(
            self.hass,
            self._prearm_notify_services,
            headline,
            body,
            tag=NOTIFY_TAG_PREARM,
        )

    # ----------------------------------------------------------- health check

    def _all_configured_entities(self) -> list[str]:
        """Every real entity across all device lists, de-duplicated, order kept."""
        seen: set[str] = set()
        out: list[str] = []
        for e in (
            self._doors + self._vibration + self._flood + self._sirens
            + self._lights + self._buttons
        ):
            if e not in seen:
                seen.add(e)
                out.append(e)
        return out

    def _entity_bases(self, entity_id: str) -> set[str]:
        obj = entity_id.split(".", 1)[1] if "." in entity_id else entity_id
        bases = {obj}
        for suffix in (
            "_contact", "_action", "_vibration", "_occupancy", "_water_leak",
            "_moisture", "_state", "_opening", "_button", "_alarm",
        ):
            if obj.endswith(suffix):
                bases.add(obj[: -len(suffix)])
        return bases

    def _battery_for(self, entity_id: str) -> float | None:
        """Battery % from the entity's own attribute or a sibling _battery sensor."""
        state = self.hass.states.get(entity_id)
        if state:
            for key in ("battery", "battery_level"):
                value = state.attributes.get(key)
                if isinstance(value, (int, float)):
                    return float(value)
        for base in self._entity_bases(entity_id):
            batt = self.hass.states.get(f"sensor.{base}_battery")
            if batt is not None:
                try:
                    return float(batt.state)
                except (ValueError, TypeError):
                    continue
        return None

    def _battery_low_for(self, entity_id: str) -> bool:
        """True if the entity or a sibling binary_sensor.<base>_battery_low is ON."""
        state = self.hass.states.get(entity_id)
        if state and state.attributes.get("battery_low") is True:
            return True
        for base in self._entity_bases(entity_id):
            low = self.hass.states.get(f"binary_sensor.{base}_battery_low")
            if low is not None and low.state == STATE_ON:
                return True
        return False

    def _last_seen_for(self, entity_id: str) -> datetime | None:
        """Most recent check-in timestamp across the entity and its Z2M siblings.

        Dry flood sensors and idle contacts rarely change state, so also check
        sibling last_seen, linkquality, battery, and voltage entities that
        update on periodic Zigbee heartbeats.
        """
        candidates: list[datetime] = []
        state = self.hass.states.get(entity_id)
        if state:
            raw = state.attributes.get("last_seen")
            if isinstance(raw, str):
                parsed = dt_util.parse_datetime(raw)
                if parsed:
                    candidates.append(dt_util.as_utc(parsed))
            ts = getattr(state, "last_reported", None) or state.last_updated
            if ts:
                candidates.append(dt_util.as_utc(ts))
        for base in self._entity_bases(entity_id):
            ls = self.hass.states.get(f"sensor.{base}_last_seen")
            if ls and ls.state not in ("unknown", "unavailable", ""):
                parsed = dt_util.parse_datetime(ls.state)
                if parsed:
                    candidates.append(dt_util.as_utc(parsed))
            for sib_suffix in ("_battery", "_linkquality", "_voltage"):
                sib = self.hass.states.get(f"sensor.{base}{sib_suffix}")
                if sib and sib.state not in ("unknown", "unavailable", ""):
                    ts = getattr(sib, "last_reported", None) or sib.last_updated
                    if ts:
                        candidates.append(dt_util.as_utc(ts))
        return max(candidates) if candidates else None

    def _stale_sensors(self) -> list[str]:
        """Door, vibration, and flood sensors silent longer than stale_hours."""
        if self._stale_hours <= 0:
            return []
        cutoff = dt_util.utcnow() - timedelta(hours=self._stale_hours)
        stale: list[str] = []
        seen: set[str] = set()
        for entity_id in self._doors + self._vibration + self._flood:
            if entity_id in seen:
                continue
            seen.add(entity_id)
            state = self.hass.states.get(entity_id)
            if state is None or state.state == "unavailable":
                continue  # already reported as offline
            last_seen = self._last_seen_for(entity_id)
            if last_seen and last_seen < cutoff:
                stale.append(entity_id)
        return stale

    @callback
    def _health_check_event(self, event) -> None:
        self.hass.async_create_task(self._async_run_health_check(force=True))

    async def _async_run_health_check(self, force: bool = False) -> None:
        """Scan every device for offline/low-battery/stale and notify if any found.

        force=True (manual "test now") also sends an all-clear so the user can
        confirm notifications are wired up.
        """
        offline: list[str] = []
        low: list[tuple[str, float | None]] = []
        for entity_id in self._all_configured_entities():
            state = self.hass.states.get(entity_id)
            if state is None or state.state == "unavailable":
                offline.append(entity_id)
                continue
            battery = self._battery_for(entity_id)
            is_low_flag = self._battery_low_for(entity_id)
            if (battery is not None and battery < self._health_battery_threshold) or is_low_flag:
                low.append((entity_id, battery))
        stale = self._stale_sensors()

        if not offline and not low and not stale:
            _LOGGER.debug("Health check passed: all devices OK")
            if force:
                count = len(self._all_configured_entities())
                await async_notify_all(
                    self.hass,
                    self._notify_services,
                    "✅ Security device health",
                    f"All {count} device{'s' if count != 1 else ''} healthy.",
                    tag=NOTIFY_TAG_HEALTH,
                )
            return

        parts: list[str] = []
        if offline:
            parts.append(
                "Offline: "
                + ", ".join(self._display_name(e) for e in offline)
            )
        if stale:
            parts.append(
                f"Silent >{self._stale_hours}h: "
                + ", ".join(self._display_name(e) for e in stale)
            )
        if low:
            parts.append(
                "Low battery: "
                + ", ".join(
                    f"{self._display_name(e)} ({b:.0f}%)" if b is not None else f"{self._display_name(e)} (low)"
                    for e, b in low
                )
            )
        message = " | ".join(parts)
        _LOGGER.warning("Health check found problems: %s", message)
        self._log("alert", f"Health check: {message}")
        self.async_write_ha_state()
        await async_notify_all(
            self.hass,
            self._notify_services,
            "⚠️ Security device health",
            message,
            tag=NOTIFY_TAG_HEALTH,
        )

    # ------------------------------------------------------------ arm/disarm

    @callback
    def _force_arm_event(self, _event) -> None:
        """Bypass any currently open/offline sensors and arm anyway."""
        self.hass.async_create_task(self.async_alarm_arm_away(force=True))

    async def async_alarm_arm_away(
        self,
        code=None,
        auto: bool = False,
        force: bool = False,
        is_retry: bool = False,
    ) -> None:
        if self._attr_alarm_state not in (
            AlarmControlPanelState.DISARMED,
            AlarmControlPanelState.ARMING,
        ):
            return

        if not auto:
            self._cancel_schedule_retry()

        open_sensors, dead_sensors, _nodata = self._blocking_sensors()
        if (open_sensors or dead_sensors) and not force:
            parts = []
            if open_sensors:
                parts.append(
                    "open: "
                    + ", ".join(self._display_name(e) for e in open_sensors)
                )
            if dead_sensors:
                parts.append(
                    "offline: "
                    + ", ".join(self._display_name(e) for e in dead_sensors)
                )
            reason = " / ".join(parts)
            # For scheduled auto-arm, retry once 60s later in case of a brief
            # door blip or dropped Zigbee packet before giving up.
            if auto and not is_retry:
                _LOGGER.warning(
                    "Scheduled arm delayed 60s (%s) - will retry once", reason
                )
                self._log("clock", f"Scheduled arm retrying in 60s ({reason})")
                self.async_write_ha_state()
                self._cancel_schedule_retry()

                @callback
                def _retry_auto_arm(_now) -> None:
                    self._schedule_retry_cancel = None
                    if self._attr_alarm_state == AlarmControlPanelState.DISARMED:
                        self.hass.async_create_task(
                            self.async_alarm_arm_away(auto=True, is_retry=True)
                        )

                self._schedule_retry_cancel = async_call_later(
                    self.hass, 60, _retry_auto_arm
                )
                return

            _LOGGER.warning("Cannot arm - %s", reason)
            self._log("alert", f"Arming refused - {reason}")
            await async_notify_all(
                self.hass,
                self._notify_services,
                "Security",
                f"Cannot arm - {reason}",
            )
            self.async_write_ha_state()
            return

        if force and (open_sensors or dead_sensors):
            bypass = set(open_sensors + dead_sensors)
            self._bypassed_sensors = bypass
            bnames = ", ".join(self._display_name(e) for e in sorted(bypass))
            _LOGGER.warning("Force-arming with bypassed sensors: %s", bnames)
            self._log("alert", f"Bypassed while arming: {bnames}")
        else:
            self._bypassed_sensors.clear()

        if self._arming_delay <= 0 or auto:
            await self._async_set_armed(auto=auto, force=force)
            return

        self._cancel_timer()
        self._attr_alarm_state = AlarmControlPanelState.ARMING
        self._delay_total = self._arming_delay
        self._delay_ends_at = dt_util.utcnow() + timedelta(seconds=self._arming_delay)
        self.async_write_ha_state()
        # During the exit delay: flash the indicator (if enabled), otherwise
        # switch it to solid armed color right away for immediate feedback.
        if self._arming_flash and self._lights:
            self._start_arming_flash()
        else:
            await self._async_apply_indicator_lights(True)

        @callback
        def _finish_arming(_now) -> None:
            self._timer_cancel = None
            self.hass.async_create_task(self._async_set_armed(force=force))

        self._timer_cancel = async_call_later(self.hass, self._arming_delay, _finish_arming)

    async def _async_set_armed(self, auto: bool = False, force: bool = False) -> None:
        self._cancel_timer()
        self._stop_arming_flash()

        # Re-verify sensors after the exit delay so a door left open while
        # exiting cannot silently arm in an open state (unless force-armed).
        open_sensors, dead_sensors, _nodata = self._blocking_sensors()
        unbypassed_open = [e for e in open_sensors if e not in self._bypassed_sensors]
        unbypassed_dead = [e for e in dead_sensors if e not in self._bypassed_sensors]
        if (unbypassed_open or unbypassed_dead) and force:
            self._bypassed_sensors.update(unbypassed_open + unbypassed_dead)
        elif unbypassed_open or unbypassed_dead:
            parts = []
            if unbypassed_open:
                parts.append(
                    "open: " + ", ".join(self._display_name(e) for e in unbypassed_open)
                )
            if unbypassed_dead:
                parts.append(
                    "offline: " + ", ".join(self._display_name(e) for e in unbypassed_dead)
                )
            reason = " / ".join(parts)
            self._attr_alarm_state = AlarmControlPanelState.DISARMED
            self._bypassed_sensors.clear()
            _LOGGER.warning("Arming aborted after exit delay - %s", reason)
            self._log("alert", f"Arming aborted - {reason}")
            self.async_write_ha_state()
            await self._async_apply_indicator_lights(False)
            await async_notify_all(
                self.hass,
                self._notify_services,
                "⚠️ Arming Failed",
                f"Could not finish arming - {reason}",
                critical=self._critical_alerts,
            )
            return

        self._offline_notified.clear()
        self._triggered_sensors.clear()
        self._attr_alarm_state = AlarmControlPanelState.ARMED_AWAY
        if self._bypassed_sensors:
            bnames = ", ".join(self._display_name(e) for e in sorted(self._bypassed_sensors))
            self._log("shield", f"System armed (bypassed: {bnames})")
        else:
            self._log("shield", "Armed by schedule" if auto else "System armed")
        self.async_write_ha_state()
        _LOGGER.info("FullStack Security armed (away)")

        await self._async_apply_indicator_lights(True)
        if self._notify_arm_disarm:
            await async_notify_all(
                self.hass, self._notify_services, "Security", "System armed"
            )

    async def _async_apply_indicator_lights(self, armed: bool) -> None:
        """Drive the indicator bulbs by state: armed color, disarmed color, or off."""
        if not self._lights:
            return
        if armed:
            await self._async_set_indicator_color(self._armed_light_color)
        elif self._disarmed_lights_on:
            await self._async_set_indicator_color(self._disarmed_light_color)
        else:
            await self.hass.services.async_call(
                "homeassistant",
                "turn_off",
                {ATTR_ENTITY_ID: self._lights},
                blocking=False,
            )

    async def _async_set_indicator_color(self, color: str) -> None:
        try:
            await self.hass.services.async_call(
                "light",
                "turn_on",
                {
                    ATTR_ENTITY_ID: self._lights,
                    "rgb_color": _hex_to_rgb(color),
                },
                blocking=False,
            )
        except Exception as err:  # noqa: BLE001 - color support varies per bulb
            _LOGGER.warning("Indicator light color failed (%s), plain turn_on", err)
            await self.hass.services.async_call(
                "light", "turn_on", {ATTR_ENTITY_ID: self._lights}, blocking=False
            )

    async def async_alarm_disarm(
        self, code=None, auto: bool = False, source: str | None = None
    ) -> None:
        was = self._attr_alarm_state
        self._cancel_timer()
        self._stop_siren_loop()
        self._stop_arming_flash()
        self._cancel_light_timeout()
        self._cancel_all_debounces()
        self._cancel_schedule_retry()
        self._offline_notified.clear()
        self._triggered_sensors.clear()
        self._bypassed_sensors.clear()
        self._attr_alarm_state = AlarmControlPanelState.DISARMED
        self._last_triggered_by = None
        if was != AlarmControlPanelState.DISARMED:
            self._log(
                "shield-off",
                source or ("Disarmed by schedule" if auto else "System disarmed"),
            )
        self.async_write_ha_state()
        _LOGGER.info("FullStack Security disarmed")

        if was == AlarmControlPanelState.TRIGGERED:
            await async_sirens_off(self.hass, self._sirens)
            # Take the now-stale ALARM notification off the phones.
            await async_clear_notification(
                self.hass, self._notify_services, NOTIFY_TAG_ALARM
            )
        if was != AlarmControlPanelState.DISARMED:
            # The lights stop whatever they were doing (alarm flash / armed
            # color) and go to the disarmed color, or off.
            await self._async_apply_indicator_lights(False)
        if was != AlarmControlPanelState.DISARMED and self._notify_arm_disarm:
            await async_notify_all(
                self.hass, self._notify_services, "Security", "System disarmed"
            )

    async def async_alarm_trigger(self, code=None) -> None:
        await self._async_trigger("manual")

    # ---------------------------------------------------------- entry delay

    @callback
    def _start_entry_delay(self, entity_id: str) -> None:
        self._cancel_timer()
        self._attr_alarm_state = AlarmControlPanelState.PENDING
        self._last_triggered_by = entity_id
        self._delay_total = self._entry_delay
        self._delay_ends_at = dt_util.utcnow() + timedelta(seconds=self._entry_delay)
        self.async_write_ha_state()
        _LOGGER.info("Entry delay started by %s (%ss)", entity_id, self._entry_delay)

        @callback
        def _entry_expired(_now) -> None:
            self._timer_cancel = None
            if self._attr_alarm_state == AlarmControlPanelState.PENDING:
                self.hass.async_create_task(self._async_trigger(entity_id))

        self._timer_cancel = async_call_later(self.hass, self._entry_delay, _entry_expired)

    # -------------------------------------------------------------- trigger

    async def _async_trigger(self, source_entity: str) -> None:
        if (
            source_entity != "manual"
            and self._attr_alarm_state == AlarmControlPanelState.DISARMED
        ):
            return
        self._cancel_timer()
        self._cancel_light_timeout()
        self._stop_arming_flash()
        self._attr_alarm_state = AlarmControlPanelState.TRIGGERED
        self._last_triggered_by = source_entity
        self._triggered_sensors = {source_entity}

        name = (
            "manual trigger"
            if source_entity == "manual"
            else self._display_name(source_entity)
        )
        self._log("alarm", f"ALARM triggered by {name}")
        self.async_write_ha_state()
        _LOGGER.warning("ALARM TRIGGERED by %s", name)
        self.hass.bus.async_fire(EVENT_TRIGGERED, {"source": source_entity, "name": name})

        await async_sirens_on(
            self.hass, self._sirens, self._siren_tone, self._siren_duration,
            self._siren_volume, self._siren_tones,
        )
        self._start_siren_loop()

        if self._lights:
            data: dict = {ATTR_ENTITY_ID: self._lights}
            if self._light_mode == "flash_long":
                data["flash"] = "long"
            elif self._light_mode == "flash_short":
                data["flash"] = "short"
            elif self._light_mode == "solid_red":
                data["color_name"] = "red"
            elif self._light_mode == "solid_white":
                data["color_name"] = "white"
            try:
                await self.hass.services.async_call("light", "turn_on", data, blocking=False)
            except Exception as err:  # noqa: BLE001 - bad flash/color support varies
                _LOGGER.warning("Light action failed (%s), retrying plain turn_on", err)
                await self.hass.services.async_call(
                    "light", "turn_on", {ATTR_ENTITY_ID: self._lights}, blocking=False
                )

            if self._light_duration > 0:

                @callback
                def _lights_timeout(_now) -> None:
                    # Flash window over: fall back to the solid armed/status
                    # color while still triggered (same bulbs do both jobs).
                    if self._attr_alarm_state == AlarmControlPanelState.TRIGGERED:
                        self.hass.async_create_task(
                            self._async_apply_indicator_lights(True)
                        )

                self._light_timeout_cancel = async_call_later(
                    self.hass, self._light_duration, _lights_timeout
                )

        await async_notify_all(
            self.hass,
            self._notify_services,
            "🚨 ALARM TRIGGERED",
            f"{name} detected activity while the system was armed.",
            critical=self._critical_alerts,
            actions=[
                {"action": NOTIFY_ACTION_DISARM, "title": "Disarm", "destructive": True},
                {"action": NOTIFY_ACTION_SILENCE, "title": "Silence siren"},
            ],
            tag=NOTIFY_TAG_ALARM,
        )
