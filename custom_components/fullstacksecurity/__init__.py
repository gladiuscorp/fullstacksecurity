"""FullStack Security - a simple Alarmo-style security system for zigbee2mqtt gear."""

from __future__ import annotations

import logging
from pathlib import Path

from homeassistant.components.frontend import (
    async_register_built_in_panel,
    async_remove_panel,
)
try:
    # The stable API for making a JS module load on every frontend page,
    # so the custom Lovelace card element is defined on dashboards too.
    from homeassistant.components.frontend import add_extra_js_url
except ImportError:  # pragma: no cover - very old HA; sidebar panel still works
    add_extra_js_url = None
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall

from .const import (
    DOMAIN,
    CONF_DEVICE_NAMES,
    CONF_DEVICE_ZONES,
    CONF_INSTANT_SENSORS,
    CONF_SIREN_TONES,
    ENTITY_LIST_KEYS,
    EVENT_FORCE_ARM,
    EVENT_RUN_HEALTH_CHECK,
    EVENT_RUN_PREARM_CHECK,
    EVENT_SKIP_SCHEDULED_ARM,
    EVENT_TEST_LIGHTS,
    EVENT_TEST_SIREN,
    EVENT_UNSKIP_SCHEDULED_ARM,
    PANEL_JS_URL,
    PANEL_NAME,
    PANEL_URL_PATH,
    SERVICE_UPDATE_CONFIG,
    SETTINGS_KEYS,
    STATIC_URL_BASE,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["alarm_control_panel", "binary_sensor"]


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up the FullStackSecurity component."""
    hass.data.setdefault(DOMAIN, {})
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up FullStackSecurity from a config entry."""
    data = hass.data.setdefault(DOMAIN, {})

    # One-time migration: the old separate "status indicator lights" list is
    # merged into the single lights list (same bulbs do status + alarm now).
    # Runs before the update listener is registered, so no reload is fired.
    legacy_indicator = entry.options.get("armed_lights")
    if legacy_indicator:
        merged = list(
            dict.fromkeys(list(entry.options.get("lights") or []) + list(legacy_indicator))
        )
        migrated = dict(entry.options)
        migrated["lights"] = merged
        migrated.pop("armed_lights", None)
        hass.config_entries.async_update_entry(entry, options=migrated)
        _LOGGER.info("Merged status indicator lights into lights: %s", merged)

    # Serve the panel javascript straight from the integration directory.
    if not data.get("static_registered"):
        await hass.http.async_register_static_paths(
            [
                StaticPathConfig(
                    STATIC_URL_BASE,
                    str(Path(__file__).parent / "www"),
                    cache_headers=False,
                )
            ]
        )
        data["static_registered"] = True

    if add_extra_js_url and not data.get("frontend_module_registered"):
        add_extra_js_url(hass, PANEL_JS_URL)
        data["frontend_module_registered"] = True
        _LOGGER.debug("Registered frontend card module: %s", PANEL_JS_URL)

    # Also register as a Lovelace resource so the mobile companion app
    # picks up the card element even when add_extra_js_url is ignored.
    if not data.get("lovelace_resource_registered"):
        try:
            from homeassistant.components.lovelace.resources import (
                ResourceStorageCollection,
            )
            if "lovelace" in hass.data and hasattr(hass.data["lovelace"], "resources"):
                resources: ResourceStorageCollection = hass.data["lovelace"].resources
                # Add if missing, or update the URL when the integration version bumps.
                existing = next(
                    (
                        r
                        for r in (resources.async_items() if hasattr(resources, "async_items") else [])
                        if r.get("url", "").startswith(STATIC_URL_BASE)
                    ),
                    None,
                )
                if not existing:
                    await resources.async_create_item(
                        {"res_type": "module", "url": PANEL_JS_URL}
                    )
                    _LOGGER.debug("Registered Lovelace resource: %s", PANEL_JS_URL)
                elif existing.get("url") != PANEL_JS_URL and existing.get("id"):
                    await resources.async_update_item(
                        existing["id"],
                        {"res_type": "module", "url": PANEL_JS_URL},
                    )
                    _LOGGER.debug("Updated Lovelace resource URL: %s", PANEL_JS_URL)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Lovelace resource registration skipped (YAML mode or unavailable)")
        data["lovelace_resource_registered"] = True

    async_register_built_in_panel(
        hass,
        component_name="custom",
        sidebar_title="Security",
        sidebar_icon="mdi:shield-home",
        frontend_url_path=PANEL_URL_PATH,
        require_admin=False,
        update=True,
        config={
            "_panel_custom": {
                "name": PANEL_NAME,
                "js_url": PANEL_JS_URL,
                "embed_iframe": False,
                "trust_external": False,
            }
        },
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    if not hass.services.has_service(DOMAIN, SERVICE_UPDATE_CONFIG):

        async def handle_update_config(call: ServiceCall) -> None:
            entries = hass.config_entries.async_entries(DOMAIN)
            if not entries:
                return
            target = entries[0]
            options = dict(target.options)
            action = call.data.get("action")

            # Require admin privileges for configuration mutations (automations
            # without a user_id and non-admin skip/unskip actions remain allowed).
            non_admin_actions = {
                "skip_next_arm",
                "skip_schedule_today",
                "unskip_scheduled_arm",
                "force_arm",
            }
            if call.context.user_id and action not in non_admin_actions:
                user = await hass.auth.async_get_user(call.context.user_id)
                if user and not user.is_admin:
                    _LOGGER.warning(
                        "update_config(%s) rejected: user %s is not an admin",
                        action,
                        user.name,
                    )
                    return

            if action in ("add", "remove"):
                list_key = call.data.get("type")
                entity_id = call.data.get("entity_id")
                if list_key not in ENTITY_LIST_KEYS or not entity_id:
                    _LOGGER.warning(
                        "update_config ignored: bad type/entity (%s / %s)",
                        list_key,
                        entity_id,
                    )
                    return
                items = list(options.get(list_key) or [])
                if action == "add" and entity_id not in items:
                    items.append(entity_id)
                elif action == "remove" and entity_id in items:
                    items.remove(entity_id)
                options[list_key] = items
                if action == "add":
                    zone = call.data.get("zone")
                    if isinstance(zone, str) and zone.strip():
                        zones = dict(options.get(CONF_DEVICE_ZONES) or {})
                        zones[entity_id] = zone.strip()[:80]
                        options[CONF_DEVICE_ZONES] = zones
                else:
                    names = dict(options.get(CONF_DEVICE_NAMES) or {})
                    zones = dict(options.get(CONF_DEVICE_ZONES) or {})
                    siren_tones = dict(options.get(CONF_SIREN_TONES) or {})
                    instant = [
                        e for e in (options.get(CONF_INSTANT_SENSORS) or [])
                        if e != entity_id
                    ]
                    names.pop(entity_id, None)
                    zones.pop(entity_id, None)
                    siren_tones.pop(entity_id, None)
                    options[CONF_DEVICE_NAMES] = names
                    options[CONF_DEVICE_ZONES] = zones
                    options[CONF_SIREN_TONES] = siren_tones
                    options[CONF_INSTANT_SENSORS] = instant
            elif action == "rename":
                entity_id = call.data.get("entity_id")
                name = call.data.get("name", "")
                configured = {
                    entity
                    for key in ENTITY_LIST_KEYS
                    for entity in (options.get(key) or [])
                }
                if not isinstance(entity_id, str) or entity_id not in configured:
                    _LOGGER.warning("update_config ignored: unknown entity %s", entity_id)
                    return
                if not isinstance(name, str):
                    _LOGGER.warning("update_config ignored: non-string device name")
                    return
                names = dict(options.get(CONF_DEVICE_NAMES) or {})
                name = name.strip()[:80]
                if name:
                    names[entity_id] = name
                else:
                    names.pop(entity_id, None)
                options[CONF_DEVICE_NAMES] = names
            elif action == "discover":
                devices = call.data.get("devices")
                zones = call.data.get("zones") or {}
                if not isinstance(devices, dict) or not isinstance(zones, dict):
                    _LOGGER.warning("update_config ignored: malformed discovery payload")
                    return
                added: set[str] = set()
                configured = {
                    entity
                    for key in ENTITY_LIST_KEYS
                    for entity in (options.get(key) or [])
                }
                for list_key in ENTITY_LIST_KEYS:
                    candidates = devices.get(list_key, [])
                    if not isinstance(candidates, list):
                        continue
                    items = list(options.get(list_key) or [])
                    for entity_id in candidates:
                        if (
                            isinstance(entity_id, str)
                            and "." in entity_id
                            and entity_id not in configured
                        ):
                            items.append(entity_id)
                            added.add(entity_id)
                            configured.add(entity_id)
                    options[list_key] = items
                saved_zones = dict(options.get(CONF_DEVICE_ZONES) or {})
                for entity_id in added:
                    zone = zones.get(entity_id)
                    if isinstance(zone, str) and zone.strip():
                        saved_zones[entity_id] = zone.strip()[:80]
                options[CONF_DEVICE_ZONES] = saved_zones
            elif action == "settings":
                for key in SETTINGS_KEYS:
                    if key in call.data:
                        options[key] = call.data[key]
            elif action in ("skip_next_arm", "skip_schedule_today"):
                # The weekly schedule stays unchanged; the alarm entity keeps
                # the skipped dates as one-day overrides. "date" is the day the
                # dashboard was showing; without it the entity picks the next
                # scheduled arm itself. ("skip_schedule_today" is the v2.15.0
                # name, kept working for existing automations.)
                skip_date = call.data.get("date")
                hass.bus.async_fire(
                    EVENT_SKIP_SCHEDULED_ARM,
                    {"date": skip_date} if isinstance(skip_date, str) else {},
                )
                return
            elif action == "unskip_scheduled_arm":
                skip_date = call.data.get("date")
                hass.bus.async_fire(
                    EVENT_UNSKIP_SCHEDULED_ARM,
                    {"date": skip_date} if isinstance(skip_date, str) else {},
                )
                return
            elif action == "health_check":
                # Manual "test now"; the alarm entity listens for this event.
                hass.bus.async_fire(EVENT_RUN_HEALTH_CHECK)
                return
            elif action == "prearm_check":
                hass.bus.async_fire(EVENT_RUN_PREARM_CHECK)
                return
            elif action == "test_siren":
                hass.bus.async_fire(EVENT_TEST_SIREN)
                return
            elif action == "test_lights":
                hass.bus.async_fire(EVENT_TEST_LIGHTS)
                return
            elif action == "force_arm":
                hass.bus.async_fire(EVENT_FORCE_ARM)
                return
            else:
                _LOGGER.warning("update_config ignored: unknown action %s", action)
                return

            hass.config_entries.async_update_entry(target, options=options)

        hass.services.async_register(DOMAIN, SERVICE_UPDATE_CONFIG, handle_update_config)

    # Best effort cleanup of the js files that v1 dumped into config/www.
    def _cleanup_legacy_files() -> None:
        www = Path(hass.config.path("www"))
        if www.is_dir():
            for stale in www.glob("fullstacksecurity-card*.js"):
                try:
                    stale.unlink()
                except OSError:
                    pass

    await hass.async_add_executor_job(_cleanup_legacy_files)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Clean up when the integration is removed entirely."""
    async_remove_panel(hass, PANEL_URL_PATH)
    if hass.services.has_service(DOMAIN, SERVICE_UPDATE_CONFIG):
        hass.services.async_remove(DOMAIN, SERVICE_UPDATE_CONFIG)


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the config entry when options change."""
    await hass.config_entries.async_reload(entry.entry_id)
