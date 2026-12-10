"""Compatibility contract tests for the Home Assistant APIs we use.

The normal repository tests deliberately run without Home Assistant installed.
This module is skipped in that environment and is exercised by the CI workflow
that installs the current stable Core and, when available, the next beta/RC.
"""

import asyncio
import inspect
import re
import unittest


try:
    from homeassistant import const as ha_const
    from homeassistant.components import mqtt
    from homeassistant.components.mqtt import util as mqtt_util
    from homeassistant.config_entries import ConfigEntry, ConfigEntryState
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers.start import async_at_started
except ImportError as err:  # pragma: no cover - exercised when HA is absent.
    ha_const = None
    mqtt = None
    mqtt_util = None
    ConfigEntry = None
    ConfigEntryState = None
    dr = None
    async_at_started = None
    _HA_IMPORT_ERROR = err
else:
    _HA_IMPORT_ERROR = None


@unittest.skipIf(
    mqtt is None,
    f"Home Assistant is not installed: {_HA_IMPORT_ERROR}",
)
class HomeAssistantCompatibilityTests(unittest.IsolatedAsyncioTestCase):
    """Verify the public/current APIs used by the integration."""

    async def test_bridge_imports_and_required_api_surface(self):
        from custom_components.lorawan_iobroker.bridge import BridgeRuntime

        self.assertIsNotNone(BridgeRuntime)
        self.assertTrue(inspect.iscoroutinefunction(mqtt.async_publish))
        self.assertTrue(inspect.iscoroutinefunction(mqtt.async_subscribe))
        self.assertTrue(callable(mqtt.async_wait_for_mqtt_client))
        self.assertTrue(callable(async_at_started))
        self.assertTrue(callable(dr.DeviceRegistry.async_get_device))
        self.assertTrue(callable(ConfigEntry.async_create_background_task))

    async def test_mqtt_availability_timeout_does_not_cancel_shared_future(self):
        """Preserve the 2026.12 fix for multiple MQTT availability waiters."""
        version = tuple(
            int(re.match(r"\d+", part).group())
            for part in ha_const.__version__.split(".")[:3]
        )
        if version < (2026, 12, 1):
            self.skipTest("Home Assistant does not yet provide the 2026.12 MQTT timeout fix")

        class FakeEntry:
            state = ConfigEntryState.SETUP_RETRY

        class FakeConfigEntries:
            def async_has_entries(self, *_args, **_kwargs):
                return True

            def async_entries(self, *_args, **_kwargs):
                return [FakeEntry()]

        class FakeHass:
            def __init__(self):
                self.data = {}
                self.loop = asyncio.get_running_loop()
                self.config_entries = FakeConfigEntries()

        hass = FakeHass()
        future = hass.loop.create_future()
        hass.data[mqtt_util.DATA_MQTT_AVAILABLE] = future
        original_timeout = mqtt_util.AVAILABILITY_TIMEOUT
        mqtt_util.AVAILABILITY_TIMEOUT = 0
        try:
            self.assertFalse(await mqtt.async_wait_for_mqtt_client(hass))
        finally:
            mqtt_util.AVAILABILITY_TIMEOUT = original_timeout

        self.assertFalse(future.cancelled())
        future.cancel()
