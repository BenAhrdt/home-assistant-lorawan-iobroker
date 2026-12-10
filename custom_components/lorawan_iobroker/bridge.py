from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections import deque
from dataclasses import dataclass
from datetime import timedelta
from inspect import isawaitable
from time import time_ns
from typing import Any

from homeassistant.components import mqtt, persistent_notification
from homeassistant.components.mqtt import device_trigger as mqtt_device_trigger
from homeassistant.components.mqtt.const import MQTT_CONNECTION_STATE
from homeassistant.components.mqtt.models import DATA_MQTT
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_ENTITY_ID, EVENT_STATE_CHANGED
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import trigger as trigger_helper
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.start import async_at_started

from .const import (
    CONF_LABEL,
    CONF_PERIODIC_INTERVAL_MINUTES,
    CONF_SOURCE,
    CONF_SOURCE_DEVICE_ID,
    DEFAULT_LABEL,
    DEFAULT_PERIODIC_INTERVAL_MINUTES,
    DEVICELESS_DEVICE_ID,
    DEVICELESS_DEVICE_MANUFACTURER,
    DEVICELESS_DEVICE_MODEL,
    DEVICELESS_DEVICE_NAME,
    DOMAIN,
)
from .registry import (
    SourceConfig,
    _device_connections,
    _device_entries,
    _device_identifiers,
    _entry_labels,
    _is_mqtt_device,
    _label_names,
    normalize,
    topic_prefix_from_source,
)

EXCLUDED_ATTRIBUTES = {
    "friendly_name",
    "icon",
    "supported_color_modes",
    "effect_list",
    "device_class",
    "state_class",
    "unit_of_measurement",
}

# Service parameters only; MQTT commands must never supply target selectors.
LIGHT_PARAMETERS = frozenset({
    "brightness", "brightness_pct", "brightness_step", "brightness_step_pct",
    "color_temp", "color_temp_kelvin", "kelvin", "rgb_color", "rgbw_color",
    "rgbww_color", "hs_color", "xy_color", "color_name", "white", "effect",
    "flash", "transition",
})

LOGGER = logging.getLogger(__name__)

MAX_PENDING_STATE_UPDATES = 2048
MAX_STATE_UPDATES_PER_PUBLISH = 50
PUBLISH_RETRY_DELAYS = (1, 5, 15, 30)


@dataclass(slots=True)
class _PendingStateUpdate:
    entity_id: str
    state: State
    sequence: int = 0


def _mqtt_client_connected(hass: HomeAssistant) -> bool | None:
    """Return the MQTT client's current state, if the client is available."""
    mqtt_data = hass.data.get(DATA_MQTT)
    if mqtt_data is None:
        return None
    client = getattr(mqtt_data, "client", None)
    connected = getattr(client, "connected", None)
    return bool(connected) if connected is not None else None


class BridgeRuntime:
    """Own all resources and serialized work for one bridge config entry."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.source = source_from_entry(entry)
        self._unloaders: list[Any] = []
        self._pending_states: deque[_PendingStateUpdate] = deque()
        self._next_sequence = 0
        self._full_sync_pending = False
        self._full_sync_sequence: int | None = None
        self._device_ids_pending = False
        self._work_available = asyncio.Event()
        self._mqtt_available = asyncio.Event()
        self._mqtt_connected = _mqtt_client_connected(hass) is True
        if self._mqtt_connected:
            self._mqtt_available.set()
        self._retry_blocked = False
        self._started = False
        self._stopped = False
        self._overflow_logged = False
        self._subscription_in_progress = False
        self._command_unsubscribe: Any | None = None
        self._notification_unsubscribe: Any | None = None
        self._worker_task: asyncio.Task[Any] | None = None
        self._subscription_task: asyncio.Task[Any] | None = None
        self._notification_task: asyncio.Task[Any] | None = None

    async def async_setup(self) -> None:
        """Register lightweight listeners and start background work."""
        LOGGER.info(
            "Starting ioBroker LoRaWAN bridge for %s: publish=%s subscribe=%s label=%s",
            self.source.source,
            data_to_iob_topic(self.source),
            data_from_iob_topic(self.source),
            self.source.label,
        )

        self._worker_task = self._create_background_task(
            self._async_publish_worker(),
            f"ioBroker LoRaWAN publish worker {self.source.source}",
        )
        self._unloaders.append(self.hass.bus.async_listen(EVENT_STATE_CHANGED, self._state_changed))
        self._unloaders.append(
            async_track_time_interval(
                self.hass,
                self._periodic_sync,
                timedelta(minutes=self.source.periodic_interval_minutes),
            )
        )
        self._unloaders.append(
            async_dispatcher_connect(
                self.hass,
                MQTT_CONNECTION_STATE,
                self._mqtt_connection_changed,
            )
        )
        self._unloaders.append(async_at_started(self.hass, self._home_assistant_started))

        self._schedule_command_subscription()
        self._schedule_notification_trigger()
        LOGGER.info("ioBroker LoRaWAN bridge initialized for %s", self.source.source)

    def add_unloader(self, unloader: Any) -> None:
        """Add a config-entry-owned unloader to this runtime."""
        self._unloaders.append(unloader)

    @callback
    def _home_assistant_started(self, _hass: HomeAssistant) -> None:
        self._started = True
        self.request_full_sync(include_device_ids=True)
        self._schedule_notification_trigger()

    @callback
    def _periodic_sync(self, _now) -> None:
        self.request_full_sync()

    @callback
    def _mqtt_connection_changed(self, connected: bool) -> None:
        if self._stopped:
            return
        self._set_mqtt_connected(bool(connected))
        if not connected:
            return
        self.request_full_sync(include_device_ids=True)
        self._schedule_command_subscription()
        self._schedule_notification_trigger()

    def _set_mqtt_connected(self, connected: bool) -> None:
        self._mqtt_connected = connected
        if connected:
            self._mqtt_available.set()
            self._retry_blocked = False
            self._work_available.set()
        else:
            self._mqtt_available.clear()

    @callback
    def _state_changed(self, event: Event) -> None:
        if self._stopped:
            return
        new_state: State | None = event.data.get("new_state")
        if new_state is None or not _state_matches_label(
            self.hass, self.source, new_state.entity_id
        ):
            return

        if len(self._pending_states) >= MAX_PENDING_STATE_UPDATES:
            # A full sync restores the latest state of every labeled entity. It
            # is safer than creating unbounded memory pressure during startup.
            self._pending_states.clear()
            self._full_sync_pending = True
            self._full_sync_sequence = self._next_sequence
            self._next_sequence += 1
            if not self._overflow_logged:
                LOGGER.warning(
                    "State update queue for %s reached %s entries; using a full sync",
                    self.source.source,
                    MAX_PENDING_STATE_UPDATES,
                )
                self._overflow_logged = True

        self._pending_states.append(
            _PendingStateUpdate(new_state.entity_id, new_state, self._next_sequence)
        )
        self._next_sequence += 1
        self._retry_blocked = False
        self._work_available.set()

    def request_device_ids(self) -> None:
        """Queue a device-id publication without starting a parallel task."""
        if self._stopped:
            return
        self._device_ids_pending = True
        self._retry_blocked = False
        self._work_available.set()

    def request_full_sync(self, *, include_device_ids: bool = False) -> None:
        """Queue one full synchronization, coalescing duplicate requests."""
        if self._stopped:
            return
        self._full_sync_pending = True
        if self._full_sync_sequence is None:
            self._full_sync_sequence = self._next_sequence
        self._next_sequence += 1
        self._device_ids_pending |= include_device_ids
        self._retry_blocked = False
        self._work_available.set()

    def _create_background_task(self, coroutine, name: str) -> asyncio.Task[Any]:
        try:
            create_task = getattr(self.entry, "async_create_background_task", None)
            if create_task is not None:
                return create_task(self.hass, coroutine, name)
            create_task = getattr(self.hass, "async_create_background_task", None)
            if create_task is not None:
                return create_task(coroutine, name)
            return self.hass.async_create_task(coroutine, name)
        except BaseException:
            coroutine.close()
            raise

    def _schedule_command_subscription(self) -> None:
        if self._stopped or self._command_unsubscribe or self._subscription_in_progress:
            return
        if self._subscription_task is not None and not self._subscription_task.done():
            return
        self._subscription_task = self._create_background_task(
            self._async_subscribe_commands(),
            f"ioBroker LoRaWAN command subscription {self.source.source}",
        )

    async def _async_subscribe_commands(self) -> None:
        if self._stopped or self._command_unsubscribe or self._subscription_in_progress:
            return
        self._subscription_in_progress = True
        try:
            wait_for_client = getattr(mqtt, "async_wait_for_mqtt_client", None)
            if wait_for_client is not None and not await wait_for_client(self.hass):
                return
            unsubscribe = mqtt.async_subscribe(
                self.hass,
                data_from_iob_topic(self.source),
                lambda msg: self._handle_command_message(msg.payload),
            )
            if isawaitable(unsubscribe):
                unsubscribe = await unsubscribe
            if self._stopped:
                if unsubscribe is not None:
                    unsubscribe()
            else:
                self._command_unsubscribe = unsubscribe
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - MQTT availability is transient.
            LOGGER.debug(
                "Could not subscribe to ioBroker LoRaWAN commands for %s: %s",
                self.source.source,
                err,
            )
        finally:
            self._subscription_in_progress = False

    def _handle_command_message(self, payload: str) -> None:
        """Forward an MQTT command while respecting the runtime lifecycle."""
        if self._stopped:
            return
        _handle_command(self.hass, self.source, payload, self)

    def _schedule_notification_trigger(self) -> None:
        if self._stopped or self._notification_unsubscribe is not None:
            return
        if self._notification_task is not None and not self._notification_task.done():
            return
        self._notification_task = self._create_background_task(
            self._async_attach_notification_trigger(),
            f"ioBroker LoRaWAN notification trigger {self.source.source}",
        )

    async def _async_attach_notification_trigger(self) -> None:
        try:
            unsubscribe = await _attach_notification_device_trigger(self.hass, self.source)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - trigger support is optional.
            LOGGER.debug(
                "Could not attach ioBroker LoRaWAN notification trigger for %s: %s",
                self.source.source,
                err,
            )
            return
        if self._stopped:
            if unsubscribe is not None:
                unsubscribe()
        elif unsubscribe is not None:
            self._notification_unsubscribe = unsubscribe

    def _mqtt_is_connected(self) -> bool:
        current = _mqtt_client_connected(self.hass)
        if current is not None and current != self._mqtt_connected:
            self._set_mqtt_connected(current)
            if current:
                self.request_full_sync(include_device_ids=True)
        return self._mqtt_connected

    async def _async_publish_worker(self) -> None:
        while not self._stopped:
            await self._work_available.wait()
            self._work_available.clear()
            if self._stopped:
                return
            if not self._started:
                continue
            # Waking after a bounded failure means either a new request or a
            # reconnect arrived. Permit that new signal to drive a retry; an
            # idle worker remains asleep and therefore cannot spin.
            if self._retry_blocked:
                self._retry_blocked = False
            if not self._mqtt_is_connected():
                await self._mqtt_available.wait()
                continue

            while not self._stopped and not self._retry_blocked:
                if not self._mqtt_is_connected():
                    break
                if self._device_ids_pending:
                    self._device_ids_pending = False
                    if not await self._publish_with_retry(
                        lambda: _publish_device_ids(self.hass, self.source)
                    ):
                        self._device_ids_pending = True
                        self._retry_blocked = True
                        break
                    continue
                if self._full_sync_pending:
                    if (
                        self._pending_states
                        and self._full_sync_sequence is not None
                        and self._pending_states[0].sequence < self._full_sync_sequence
                    ):
                        batch = self._take_state_batch(self._full_sync_sequence)
                        if await self._publish_with_retry(
                            lambda: _publish_state_updates(self.hass, self.source, batch)
                        ):
                            continue
                        for update in reversed(batch):
                            self._pending_states.appendleft(update)
                        self._retry_blocked = True
                        break
                    self._full_sync_pending = False
                    if await self._publish_with_retry(
                        lambda: _publish_all_labeled(self.hass, self.source)
                    ):
                        self._full_sync_sequence = None
                        continue
                    else:
                        self._full_sync_pending = True
                        self._retry_blocked = True
                        break
                if not self._pending_states:
                    break
                batch = self._take_state_batch()
                if await self._publish_with_retry(
                    lambda: _publish_state_updates(self.hass, self.source, batch)
                ):
                    continue
                for update in reversed(batch):
                    self._pending_states.appendleft(update)
                self._retry_blocked = True

    def _take_state_batch(self, before_sequence: int | None = None) -> list[_PendingStateUpdate]:
        batch: list[_PendingStateUpdate] = []
        entity_ids: set[str] = set()
        while self._pending_states and len(batch) < MAX_STATE_UPDATES_PER_PUBLISH:
            update = self._pending_states[0]
            if before_sequence is not None and update.sequence >= before_sequence:
                break
            if update.entity_id in entity_ids:
                break
            self._pending_states.popleft()
            batch.append(update)
            entity_ids.add(update.entity_id)
        return batch

    async def _publish_with_retry(self, publish) -> bool:
        for attempt in range(len(PUBLISH_RETRY_DELAYS) + 1):
            if not self._mqtt_is_connected():
                self._mqtt_available.clear()
                return False
            try:
                await publish()
                return True
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - broker failures are recoverable.
                if not self._mqtt_is_connected():
                    self._mqtt_available.clear()
                    return False
                if attempt == len(PUBLISH_RETRY_DELAYS):
                    LOGGER.warning(
                        "MQTT publish for %s failed after %s attempts: %s",
                        self.source.source,
                        attempt + 1,
                        err,
                    )
                    return False
                LOGGER.debug(
                    "MQTT publish for %s failed (attempt %s); retrying in %ss: %s",
                    self.source.source,
                    attempt + 1,
                    PUBLISH_RETRY_DELAYS[attempt],
                    err,
                )
                await asyncio.sleep(PUBLISH_RETRY_DELAYS[attempt])
        return False

    async def async_unload(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self._work_available.set()
        self._mqtt_available.set()
        for unloader in reversed(self._unloaders):
            with contextlib.suppress(Exception):
                result = unloader()
                if isawaitable(result):
                    await result
        self._unloaders.clear()
        for task in (self._subscription_task, self._notification_task, self._worker_task):
            if task is None or task.done():
                continue
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if self._command_unsubscribe is not None:
            with contextlib.suppress(Exception):
                self._command_unsubscribe()
            self._command_unsubscribe = None
        if self._notification_unsubscribe is not None:
            with contextlib.suppress(Exception):
                self._notification_unsubscribe()
            self._notification_unsubscribe = None


async def async_setup_bridge(hass: HomeAssistant, entry: ConfigEntry) -> BridgeRuntime:
    runtime = BridgeRuntime(hass, entry)
    try:
        await runtime.async_setup()
    except BaseException:
        await runtime.async_unload()
        raise
    return runtime


def data_to_iob_topic(source: SourceConfig) -> str:
    return f"{source.topic_prefix}/{source.topic_prefix.split('/')[-1]}_bridge_datatoiob/set"


def data_from_iob_topic(source: SourceConfig) -> str:
    return f"{source.topic_prefix}/{source.topic_prefix.split('/')[-1]}_bridge_datafromiob/state"


def source_from_entry(entry: ConfigEntry) -> SourceConfig:
    source = entry.data.get(CONF_SOURCE, entry.title)
    return SourceConfig(
        entry_id=entry.entry_id,
        title=entry.title,
        source=source,
        topic_prefix=topic_prefix_from_source(source),
        label=entry.data.get(CONF_LABEL, DEFAULT_LABEL),
        source_device_id=entry.data.get(CONF_SOURCE_DEVICE_ID),
        periodic_interval_minutes=int(
            entry.options.get(
                CONF_PERIODIC_INTERVAL_MINUTES,
                DEFAULT_PERIODIC_INTERVAL_MINUTES,
            )
        ),
    )


async def _attach_notification_device_trigger(hass: HomeAssistant, source: SourceConfig):
    source_devices = _notification_candidate_devices(hass, source)

    if not source_devices:
        LOGGER.debug("No MQTT bridge notification candidate device found for %s", source.source)
        return None

    for device in source_devices:
        try:
            triggers = await mqtt_device_trigger.async_get_triggers(hass, device.id)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - a candidate may disappear during startup.
            LOGGER.debug(
                "Could not inspect MQTT notification triggers for %s on device %s: %s",
                source.source,
                device.id,
                err,
            )
            continue
        LOGGER.debug(
            "MQTT notification candidate for %s: device=%s name=%s score=%s triggers=%s",
            source.source,
            device.id,
            device.name_by_user or device.name,
            _notification_device_score(source, device),
            triggers,
        )
        trigger = next(
            (
                item
                for item in triggers
                if item.get("type") == "notification"
                and item.get("subtype") == "general"
            ),
            None,
        )
        if trigger is None:
            continue

        try:
            return await _initialize_notification_trigger(hass, source, device.id)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - try another candidate.
            LOGGER.debug(
                "Could not attach advertised MQTT notification trigger for %s on device %s: %s",
                source.source,
                device.id,
                err,
            )

    LOGGER.debug(
        "No advertised MQTT notification/general trigger found for %s; trying direct attach on %s candidate device(s)",
        source.source,
        len(source_devices),
    )
    for device in source_devices:
        try:
            return await _initialize_notification_trigger(hass, source, device.id)
        except Exception as err:  # noqa: BLE001 - keep setup alive and try remaining candidates.
            LOGGER.warning(
                "Direct notification trigger attach failed for %s on device %s: %s",
                source.source,
                device.id,
                err,
            )

    LOGGER.debug("No MQTT notification/general device trigger could be attached for %s", source.source)
    return None


def _notification_candidate_devices(
    hass: HomeAssistant,
    source: SourceConfig,
) -> list[dr.DeviceEntry]:
    """Find the MQTT bridge device that owns the notification trigger.

    The device overview intentionally follows via_device_id so child devices are
    shown under a source. The notification trigger must be attached to the
    actual MQTT bridge/source device, not to one of its children.
    """
    device_registry = dr.async_get(hass)
    scored_devices: list[tuple[int, str, dr.DeviceEntry]] = []

    if source.source_device_id:
        source_device = device_registry.async_get(source.source_device_id)
        if source_device is not None and _is_mqtt_device(hass, source_device):
            scored_devices.append(
                (
                    1000,
                    (source_device.name_by_user or source_device.name or "").lower(),
                    source_device,
                )
            )
        elif source_device is not None:
            LOGGER.warning(
                "Configured notification source device for %s is not an MQTT device: %s (%s)",
                source.source,
                source_device.id,
                source_device.name_by_user or source_device.name,
            )
        else:
            LOGGER.warning(
                "Configured notification source device for %s no longer exists: %s",
                source.source,
                source.source_device_id,
            )

    for device in _device_entries(device_registry):
        if not _is_mqtt_device(hass, device):
            continue
        if source.source_device_id and device.id == source.source_device_id:
            continue
        score = _notification_device_score(source, device)
        if score <= 0:
            continue
        scored_devices.append((score, (device.name_by_user or device.name or "").lower(), device))

    scored_devices.sort(key=lambda item: (-item[0], item[1]))
    return [device for _, _, device in scored_devices]


def _notification_device_score(source: SourceConfig, device: dr.DeviceEntry) -> int:
    source_norm = normalize(source.source)
    bridge_slug = source.topic_prefix.split("/")[-1]
    candidates = _notification_device_tokens(device)
    score = 0

    for value in candidates:
        token = normalize(value)
        if not token:
            continue
        if token == source_norm or token == bridge_slug:
            score = max(score, 100)
        elif token in {
            f"{source_norm}_bridge",
            f"{bridge_slug}_bridge",
            f"{source_norm}_bridge_datatoiob",
            f"{source_norm}_bridge_datafromiob",
        }:
            score = max(score, 95)
        elif source_norm and token.startswith(f"{source_norm}_bridge"):
            score = max(score, 90)
        elif source_norm and token.startswith(f"{source_norm}_"):
            score = max(score, 45)
        elif source_norm and source_norm in token:
            score = max(score, 20)

    # Prefer adapter/bridge-like devices over normal endpoint devices if both
    # happen to contain the source token in their identifiers.
    bridge_hint = any(
        hint in normalize(value)
        for value in candidates
        for hint in ("bridge", "adapter", "datatoiob", "datafromiob")
    )
    if bridge_hint and score:
        score += 10

    return score


def _notification_device_tokens(device: dr.DeviceEntry) -> list[str]:
    tokens = [
        device.id,
        device.name,
        device.name_by_user,
        device.manufacturer,
        device.model,
        device.sw_version,
        device.hw_version,
    ]
    tokens.extend(_device_identifiers(device))
    tokens.extend(_device_connections(device))
    return [str(token) for token in tokens if token]


async def _initialize_notification_trigger(
    hass: HomeAssistant,
    source: SourceConfig,
    device_id: str,
):
    config = {
        "platform": "device",
        "domain": "mqtt",
        "device_id": device_id,
        "type": "notification",
        "subtype": "general",
    }
    LOGGER.debug(
        "Initializing HA automation-style MQTT device notification trigger for %s on device %s",
        source.source,
        device_id,
    )

    async def action(variables: dict[str, Any], context=None) -> None:
        _handle_notification_trigger(hass, source, variables)

    unsubscribe = trigger_helper.async_initialize_triggers(
        hass,
        [config],
        action,
        "lorawan_iobroker",
        f"{source.source} notification",
        LOGGER.debug,
    )
    if hasattr(unsubscribe, "__await__"):
        unsubscribe = await unsubscribe
    return unsubscribe


def _handle_notification_trigger(hass: HomeAssistant, source: SourceConfig, variables: dict[str, Any]) -> None:
    trigger = variables.get("trigger", {})
    payload = trigger.get("payload", "")

    LOGGER.debug("Received ioBroker LoRaWAN notification for %s: %s", source.source, payload)
    persistent_notification.async_create(
        hass,
        str(payload),
        title="LoRaWAN Adapter",
        notification_id=f"lorawan_iobroker_{source.entry_id}_{time_ns()}",
    )
    runtime = hass.data.get(DOMAIN, {}).get(source.entry_id)
    if isinstance(runtime, BridgeRuntime):
        runtime.request_device_ids()


def _state_matches_label(hass: HomeAssistant, source: SourceConfig, entity_id: str) -> bool:
    entity_registry = er.async_get(hass)
    entity = entity_registry.async_get(entity_id)
    if entity is None:
        return False

    labels = {label.lower() for label in _label_names(hass, _entry_labels(entity))}
    if source.label.lower() in labels:
        return True

    if entity.device_id is None:
        return False

    device_registry = dr.async_get(hass)
    device = device_registry.async_get(entity.device_id)
    return bool(
        device
        and source.label.lower()
        in {label.lower() for label in _label_names(hass, _entry_labels(device))}
    )


def _all_labeled_entities(hass: HomeAssistant, source: SourceConfig) -> list[str]:
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    target = source.label.lower()
    device_label_matches: dict[str, bool] = {}
    entity_ids: list[str] = []

    for entity in entity_registry.entities.values():
        state = hass.states.get(entity.entity_id)
        if state is None:
            continue
        entity_labels = {
            label.lower() for label in _label_names(hass, _entry_labels(entity))
        }
        if target in entity_labels:
            entity_ids.append(entity.entity_id)
            continue
        if entity.device_id is None:
            continue
        if entity.device_id not in device_label_matches:
            device = device_registry.async_get(entity.device_id)
            device_label_matches[entity.device_id] = bool(
                device
                and target
                in {label.lower() for label in _label_names(hass, _entry_labels(device))}
            )
        if device_label_matches[entity.device_id]:
            entity_ids.append(entity.entity_id)

    return entity_ids


async def _publish_device_ids(hass: HomeAssistant, source: SourceConfig) -> None:
    device_registry = dr.async_get(hass)
    devices: dict[str, dict[str, str]] = {}
    for device in _device_entries(device_registry):
        for identifier_parts in device.identifiers:
            if len(identifier_parts) < 2:
                continue
            domain, *identifier = identifier_parts
            if domain == "mqtt":
                devices[":".join(str(part) for part in identifier)] = {"deviceId": device.id}

    await mqtt.async_publish(
        hass,
        data_to_iob_topic(source),
        json.dumps({"version": "1.1.1", "deviceIds": True, "devices": devices}, default=str),
        qos=0,
        retain=False,
    )
    LOGGER.debug("Published %s MQTT device ids to %s", len(devices), data_to_iob_topic(source))


async def _publish_all_labeled(hass: HomeAssistant, source: SourceConfig) -> None:
    await _publish_entities(hass, source, _all_labeled_entities(hass, source), discovery=True)


async def async_publish_periodic_message(hass: HomeAssistant, entry: ConfigEntry) -> None:
    runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if isinstance(runtime, BridgeRuntime):
        runtime.request_full_sync()
        return
    source = source_from_entry(entry)
    await _publish_all_labeled(hass, source)


async def _publish_entities(hass: HomeAssistant, source: SourceConfig, entity_ids: list[str], discovery: bool) -> None:
    entities = {}
    for entity_id in entity_ids:
        state = hass.states.get(entity_id)
        if state is None:
            continue
        entities[entity_id] = _entity_payload(hass, state)

    if not entities and not discovery:
        return

    await _publish_entity_payload(hass, source, entities, discovery)


async def _publish_state_updates(
    hass: HomeAssistant,
    source: SourceConfig,
    updates: list[_PendingStateUpdate],
) -> None:
    entities = {
        update.entity_id: _entity_payload(hass, update.state)
        for update in updates
    }
    if entities:
        await _publish_entity_payload(hass, source, entities, False)


async def _publish_entity_payload(
    hass: HomeAssistant,
    source: SourceConfig,
    entities: dict[str, dict[str, Any]],
    discovery: bool,
) -> None:
    payload: dict[str, Any] = {"version": "1.1.1", "entities": entities}
    if discovery:
        payload["discovery"] = True

    await mqtt.async_publish(
        hass,
        data_to_iob_topic(source),
        json.dumps(payload, default=str),
        qos=0,
        retain=False,
    )
    LOGGER.debug(
        "Published %s entities to %s discovery=%s",
        len(entities),
        data_to_iob_topic(source),
        discovery,
    )


def _entity_payload(hass: HomeAssistant, state: State) -> dict[str, Any]:
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    entity = entity_registry.async_get(state.entity_id)
    device = device_registry.async_get(entity.device_id) if entity and entity.device_id else None
    domain = state.entity_id.split(".", 1)[0]
    device_payload = (
        {
            "id": device.id,
            "name": device.name_by_user or device.name,
            "manufacturer": device.manufacturer,
            "model": device.model,
        }
        if device
        else {
            "id": DEVICELESS_DEVICE_ID,
            "name": DEVICELESS_DEVICE_NAME,
            "manufacturer": DEVICELESS_DEVICE_MANUFACTURER,
            "model": DEVICELESS_DEVICE_MODEL,
        }
    )

    return {
        "entity_id": state.entity_id,
        "domain": domain,
        "state": state.state,
        "available": state.state not in ("unknown", "unavailable"),
        "unique_id": entity.unique_id if entity else state.entity_id,
        "friendly_name": state.attributes.get("friendly_name", state.entity_id),
        "device_class": state.attributes.get("device_class"),
        "state_class": state.attributes.get("state_class"),
        "unit_of_measurement": state.attributes.get("unit_of_measurement"),
        "last_changed": state.last_changed.isoformat(),
        "last_updated": state.last_updated.isoformat(),
        "attributes": {
            key: value
            for key, value in state.attributes.items()
            if key not in EXCLUDED_ATTRIBUTES
        },
        "capabilities": _capabilities(domain, state),
        "device": device_payload,
    }


def _capabilities(domain: str, state: State) -> dict[str, Any]:
    capabilities: dict[str, Any] = {}
    if "supported_color_modes" in state.attributes:
        capabilities["supported_color_modes"] = state.attributes["supported_color_modes"]
    if "effect_list" in state.attributes:
        capabilities["effects"] = {
            "states": {str(index): effect for index, effect in enumerate(state.attributes["effect_list"])}
        }
    if domain == "cover" and "supported_features" in state.attributes:
        features = int(state.attributes.get("supported_features") or 0)
        commands = {}
        if features & 1:
            commands["1"] = "open"
        if features & 2:
            commands["2"] = "close"
        if features & 8:
            commands["8"] = "stop"
        if commands:
            capabilities["commands"] = {"states": commands}
    return capabilities


def _handle_command(
    hass: HomeAssistant,
    source: SourceConfig,
    payload: str,
    runtime: BridgeRuntime | None = None,
) -> None:
    LOGGER.debug("Received ioBroker LoRaWAN command on %s: %s", data_from_iob_topic(source), payload)
    try:
        data = json.loads(payload)
    except (TypeError, ValueError) as err:
        LOGGER.warning("Ignoring invalid ioBroker LoRaWAN JSON payload: %s", err)
        return

    def schedule_command() -> None:
        if runtime is not None and runtime._stopped:
            return
        command = _async_handle_command_safe(hass, source, data)
        try:
            hass.async_create_task(command, name="ioBroker LoRaWAN command")
        except Exception:  # noqa: BLE001 - close the coroutine on shutdown races.
            command.close()
            LOGGER.debug("Could not schedule ioBroker LoRaWAN command", exc_info=True)

    try:
        hass.loop.call_soon_threadsafe(schedule_command)
    except RuntimeError:
        LOGGER.debug("Could not schedule ioBroker LoRaWAN command: event loop is closed")


async def _async_handle_command_safe(
    hass: HomeAssistant,
    source: SourceConfig,
    payload: dict[str, Any],
) -> None:
    try:
        await _async_handle_command(hass, source, payload)
    except asyncio.CancelledError:
        raise
    except Exception as err:  # noqa: BLE001 - malformed command values are isolated.
        LOGGER.warning("Ignoring ioBroker LoRaWAN command after an error: %s", err)


async def _async_handle_command(hass: HomeAssistant, source: SourceConfig, payload: dict[str, Any]) -> None:
    if not isinstance(payload, dict):
        LOGGER.warning("Ignoring ioBroker LoRaWAN command because payload is not an object: %s", payload)
        return

    if "entity_id" in payload:
        await _handle_attribute_command(hass, source, payload)
        return

    if not payload:
        LOGGER.warning("Ignoring empty ioBroker LoRaWAN command")
        return
    entity_id = next(iter(payload))
    await _handle_simple_command(hass, source, entity_id, payload[entity_id])


async def _handle_attribute_command(hass: HomeAssistant, source: SourceConfig, payload: dict[str, Any]) -> None:
    entity_id = payload.get("entity_id")
    attribute = payload.get("attribute")
    value = payload.get("value", payload.get("state"))
    if not isinstance(entity_id, str) or "." not in entity_id:
        LOGGER.warning("Ignoring command without valid entity_id: %s", payload)
        return
    if not _command_allowed_for_entity(hass, source, entity_id):
        LOGGER.warning(
            "Ignoring command for %s because it is neither labeled %s nor matched to %s",
            entity_id,
            source.label,
            source.source,
        )
        return
    domain = entity_id.split(".", 1)[0]

    if attribute in (None, "state", "value"):
        await _handle_simple_command(hass, source, entity_id, value)
    elif domain == "lock" and attribute == "command":
        service = {"lock": "lock", "unlock": "unlock", "open": "open"}.get(str(value).lower().strip())
        if service:
            await _call_service(hass, domain, service, {ATTR_ENTITY_ID: entity_id})
    elif domain == "climate" and attribute == "temperature":
        await _call_service(hass, domain, "set_temperature", {ATTR_ENTITY_ID: entity_id, "temperature": float(value)})
    elif domain == "humidifier" and attribute == "humidity":
        await _call_service(hass, domain, "set_humidity", {ATTR_ENTITY_ID: entity_id, "humidity": int(value)})
    elif domain == "humidifier" and attribute == "mode":
        await _call_service(hass, domain, "set_mode", {ATTR_ENTITY_ID: entity_id, "mode": value})
    elif domain == "light" and isinstance(attribute, str) and attribute in LIGHT_PARAMETERS:
        cast_value = int(value) if attribute in ("brightness", "transition") else value
        await _call_service(hass, domain, "turn_on", {ATTR_ENTITY_ID: entity_id, attribute: cast_value})
    elif domain == "cover" and attribute == "command":
        service = {"open": "open_cover", "close": "close_cover", "stop": "stop_cover"}.get(str(value).lower().strip())
        if service:
            await _call_service(hass, domain, service, {ATTR_ENTITY_ID: entity_id})
    elif domain == "cover" and attribute == "position":
        await _call_service(hass, domain, "set_cover_position", {ATTR_ENTITY_ID: entity_id, "position": int(value)})
    elif domain in ("number", "input_number") and attribute in ("value", "state"):
        await _call_service(hass, domain, "set_value", {ATTR_ENTITY_ID: entity_id, "value": float(value)})
    elif domain in ("text", "input_text") and attribute in ("value", "state"):
        await _call_service(hass, domain, "set_value", {ATTR_ENTITY_ID: entity_id, "value": str(value)})
    elif domain == "select" and attribute in ("option", "value", "state"):
        await _call_service(hass, domain, "select_option", {ATTR_ENTITY_ID: entity_id, "option": str(value)})
    else:
        LOGGER.warning("No command handler matched payload: %s", payload)


async def _handle_simple_command(hass: HomeAssistant, source: SourceConfig, entity_id: str, value: Any) -> None:
    if "." not in entity_id:
        LOGGER.warning("Ignoring simple command with invalid entity_id: %s", entity_id)
        return
    if not _command_allowed_for_entity(hass, source, entity_id):
        LOGGER.warning(
            "Ignoring simple command for %s because it is neither labeled %s nor matched to %s",
            entity_id,
            source.label,
            source.source,
        )
        return
    domain = entity_id.split(".", 1)[0]
    truthy = _truthy(value)

    if domain == "button":
        await _call_service(hass, domain, "press", {ATTR_ENTITY_ID: entity_id})
    elif domain in ("switch", "light", "input_boolean", "humidifier"):
        await _call_service(hass, domain, "turn_on" if truthy else "turn_off", {ATTR_ENTITY_ID: entity_id})
    elif domain == "cover":
        if value in ("open", "on", True, "1", 1):
            service = "open_cover"
        elif value in ("stop", "8", 8):
            service = "stop_cover"
        else:
            service = "close_cover"
        await _call_service(hass, domain, service, {ATTR_ENTITY_ID: entity_id})
    elif domain == "lock":
        await _call_service(hass, domain, "lock" if value in ("lock", "on", True, "1", 1) else "unlock", {ATTR_ENTITY_ID: entity_id})
    elif domain in ("number", "input_number"):
        await _call_service(hass, domain, "set_value", {ATTR_ENTITY_ID: entity_id, "value": float(value)})
    elif domain in ("text", "input_text"):
        await _call_service(hass, domain, "set_value", {ATTR_ENTITY_ID: entity_id, "value": str(value)})
    elif domain == "select":
        await _call_service(hass, domain, "select_option", {ATTR_ENTITY_ID: entity_id, "option": str(value)})
    else:
        LOGGER.warning("No simple command handler for domain %s entity %s value %s", domain, entity_id, value)


async def _call_service(hass: HomeAssistant, domain: str, service: str, data: dict[str, Any]) -> None:
    LOGGER.debug("Calling HA service %s.%s with %s", domain, service, data)
    await hass.services.async_call(domain, service, data, blocking=False)


def _truthy(value: Any) -> bool:
    return value is True or str(value).lower().strip() in ("true", "on", "1", "open", "lock")


def _command_allowed_for_entity(hass: HomeAssistant, source: SourceConfig, entity_id: str) -> bool:
    entity_registry = er.async_get(hass)
    entity = entity_registry.async_get(entity_id)
    if entity is None:
        return False

    if _state_matches_label(hass, source, entity_id):
        return True

    if entity.device_id is None:
        return False

    device_registry = dr.async_get(hass)
    device = device_registry.async_get(entity.device_id)
    if device is None:
        return False

    from .registry import _matches_source

    return _matches_source(source, device, device_registry)
