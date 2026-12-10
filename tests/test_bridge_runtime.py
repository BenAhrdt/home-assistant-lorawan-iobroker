"""Regression tests for the bridge worker without a Home Assistant install.

The repository's CI intentionally does not install Home Assistant. These tests
load the runtime class in isolation and exercise the lifecycle/queue contract
with small fakes; the existing security tests cover the command handlers.
"""

import ast
import asyncio
import json
import logging
import threading
from collections import deque
from pathlib import Path
from types import SimpleNamespace
import unittest


ROOT = Path(__file__).resolve().parents[1] / "custom_components/lorawan_iobroker"


def load_runtime():
    tree = ast.parse((ROOT / "bridge.py").read_text())
    selected = [
        ast.ImportFrom(
            module="__future__",
            names=[ast.alias(name="annotations")],
            level=0,
        )
    ]
    names = {
        "MAX_PENDING_STATE_UPDATES",
        "MAX_STATE_UPDATES_PER_PUBLISH",
        "PUBLISH_RETRY_DELAYS",
        "_PendingStateUpdate",
        "BridgeRuntime",
        "data_to_iob_topic",
        "data_from_iob_topic",
        "_handle_command",
        "_publish_entity_payload",
    }
    for node in tree.body:
        if getattr(node, "name", None) in names or (
            isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id in names for target in node.targets)
        ):
            selected.append(node)

    namespace = {
        "asyncio": asyncio,
        "contextlib": __import__("contextlib"),
        "json": json,
        "deque": deque,
        "dataclass": __import__("dataclasses").dataclass,
        "isawaitable": __import__("inspect").isawaitable,
        "Any": object,
        "State": object,
        "callback": lambda function: function,
        "LOGGER": logging.getLogger("bridge-runtime-test"),
        "DATA_MQTT": "mqtt",
        "_mqtt_client_connected": lambda hass: hass.connected,
        "source_from_entry": lambda entry: entry.source,
        "data_to_iob_topic": lambda source: f"{source.topic_prefix}/lorawan_1_bridge_datatoiob/set",
        "data_from_iob_topic": lambda source: f"{source.topic_prefix}/lorawan_1_bridge_iobtodata",
        "_state_matches_label": lambda *args: True,
    }
    exec(
        compile(ast.fix_missing_locations(ast.Module(body=selected, type_ignores=[])), "bridge.py", "exec"),
        namespace,
    )
    return namespace


def make_runtime(namespace, *, connected=False):
    runtime = namespace["BridgeRuntime"].__new__(namespace["BridgeRuntime"])
    runtime.hass = SimpleNamespace(data={}, connected=connected)
    runtime.entry = SimpleNamespace()
    runtime.source = SimpleNamespace(source="LoRaWAN.1", topic_prefix="lorawan_1/lorawan_1")
    runtime._unloaders = []
    runtime._pending_states = deque()
    runtime._next_sequence = 0
    runtime._full_sync_pending = False
    runtime._full_sync_sequence = None
    runtime._device_ids_pending = False
    runtime._work_available = asyncio.Event()
    runtime._mqtt_available = asyncio.Event()
    runtime._mqtt_connected = connected
    if connected:
        runtime._mqtt_available.set()
    runtime._retry_blocked = False
    runtime._started = True
    runtime._stopped = False
    runtime._overflow_logged = False
    runtime._subscription_in_progress = False
    runtime._command_unsubscribe = None
    runtime._notification_unsubscribe = None
    runtime._worker_task = None
    runtime._subscription_task = None
    runtime._notification_task = None
    return runtime


class BridgeRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ns = load_runtime()
        self.published = []

        async def publish_device_ids(_hass, _source):
            self.published.append("device_ids")

        async def publish_full(_hass, _source):
            self.published.append("full_sync")

        async def publish_states(_hass, _source, updates):
            self.published.append([update.entity_id for update in updates])

        self.ns["_publish_device_ids"] = publish_device_ids
        self.ns["_publish_all_labeled"] = publish_full
        self.ns["_publish_state_updates"] = publish_states

    async def _stop(self, runtime):
        runtime._stopped = True
        runtime._work_available.set()
        runtime._mqtt_available.set()
        if runtime._worker_task is not None:
            await runtime._worker_task

    async def _wait_until(self, predicate):
        for _ in range(100):
            if predicate():
                return
            await asyncio.sleep(0)
        self.fail("worker did not make progress")

    async def test_normal_start_publishes_ids_then_full_sync_serially(self):
        runtime = make_runtime(self.ns, connected=True)
        runtime._worker_task = asyncio.create_task(runtime._async_publish_worker())
        runtime.request_full_sync(include_device_ids=True)
        await self._wait_until(lambda: self.published == ["device_ids", "full_sync"])
        await self._stop(runtime)

    async def test_full_sync_does_not_overwrite_older_queued_state(self):
        runtime = make_runtime(self.ns, connected=True)
        runtime._pending_states.append(
            self.ns["_PendingStateUpdate"]("sensor.before_sync", object(), 0)
        )
        runtime._next_sequence = 1
        runtime._worker_task = asyncio.create_task(runtime._async_publish_worker())
        runtime.request_full_sync()
        await self._wait_until(lambda: self.published == [["sensor.before_sync"], "full_sync"])
        await self._stop(runtime)

    async def test_start_without_broker_does_not_publish(self):
        runtime = make_runtime(self.ns)
        runtime._worker_task = asyncio.create_task(runtime._async_publish_worker())
        runtime.request_full_sync(include_device_ids=True)
        await asyncio.sleep(0)
        self.assertEqual(self.published, [])
        await self._stop(runtime)

    async def test_delayed_mqtt_availability_releases_queued_sync(self):
        runtime = make_runtime(self.ns)
        runtime._worker_task = asyncio.create_task(runtime._async_publish_worker())
        runtime.request_full_sync(include_device_ids=True)
        await asyncio.sleep(0)
        runtime.hass.connected = True
        runtime._set_mqtt_connected(True)
        await self._wait_until(lambda: self.published == ["device_ids", "full_sync"])
        await self._stop(runtime)

    async def test_disconnect_during_publish_is_requeued_without_task_exception(self):
        runtime = make_runtime(self.ns, connected=True)
        failed_once = False

        async def disconnecting_publish(_hass, _source):
            nonlocal failed_once
            self.published.append("attempt")
            if not failed_once:
                failed_once = True
                runtime.hass.connected = False
                runtime._set_mqtt_connected(False)
                raise RuntimeError("connection lost")

        self.ns["_publish_all_labeled"] = disconnecting_publish
        runtime._worker_task = asyncio.create_task(runtime._async_publish_worker())
        runtime.request_full_sync()
        await self._wait_until(lambda: runtime._retry_blocked)
        self.assertEqual(self.published, ["attempt"])
        await self._stop(runtime)

    async def test_reconnect_requests_automatic_full_sync(self):
        runtime = make_runtime(self.ns)
        runtime._worker_task = asyncio.create_task(runtime._async_publish_worker())
        runtime.hass.connected = True
        runtime._set_mqtt_connected(True)
        runtime.request_full_sync(include_device_ids=True)
        await self._wait_until(lambda: self.published == ["device_ids", "full_sync"])
        await self._stop(runtime)

    async def test_state_queue_batches_distinct_entities_but_preserves_repeated_changes(self):
        runtime = make_runtime(self.ns, connected=True)
        pending = self.ns["_PendingStateUpdate"]
        runtime._pending_states.extend(
            [pending("sensor.a", object()), pending("sensor.b", object()), pending("sensor.a", object())]
        )
        first = runtime._take_state_batch()
        second = runtime._take_state_batch()
        self.assertEqual([item.entity_id for item in first], ["sensor.a", "sensor.b"])
        self.assertEqual([item.entity_id for item in second], ["sensor.a"])

    async def test_state_queue_is_bounded_and_falls_back_to_full_sync(self):
        runtime = make_runtime(self.ns)
        event = lambda entity_id: SimpleNamespace(data={"new_state": SimpleNamespace(entity_id=entity_id)})
        for index in range(self.ns["MAX_PENDING_STATE_UPDATES"] + 1):
            runtime._state_changed(event(f"sensor.{index}"))
        self.assertLessEqual(len(runtime._pending_states), self.ns["MAX_PENDING_STATE_UPDATES"])
        self.assertTrue(runtime._full_sync_pending)

    async def test_periodic_and_manual_sync_requests_are_coalesced(self):
        runtime = make_runtime(self.ns)
        runtime._pending_states.append(self.ns["_PendingStateUpdate"]("sensor.old", object()))
        runtime._periodic_sync(None)
        runtime.request_full_sync(include_device_ids=True)
        self.assertEqual(len(runtime._pending_states), 1)
        self.assertTrue(runtime._full_sync_pending)
        self.assertTrue(runtime._device_ids_pending)

    async def test_publish_retry_has_a_bounded_attempt_count(self):
        runtime = make_runtime(self.ns, connected=True)
        self.ns["PUBLISH_RETRY_DELAYS"] = (0, 0)
        attempts = 0

        async def fail():
            nonlocal attempts
            attempts += 1
            raise RuntimeError("broker rejected publish")

        self.assertFalse(await runtime._publish_with_retry(fail))
        self.assertEqual(attempts, 3)

    async def test_unload_removes_listeners_and_cancels_worker(self):
        runtime = make_runtime(self.ns)
        removed = []
        runtime._unloaders = [lambda: removed.append(True)]
        runtime._worker_task = asyncio.create_task(asyncio.sleep(60))
        await runtime.async_unload()
        self.assertEqual(removed, [True])
        self.assertTrue(runtime._worker_task.cancelled())
        self.assertTrue(runtime._stopped)

    async def test_unload_is_idempotent_for_reload_and_reenable(self):
        runtime = make_runtime(self.ns)
        await runtime.async_unload()
        await runtime.async_unload()
        self.assertTrue(runtime._stopped)

    async def test_multiple_runtime_instances_keep_queues_independent(self):
        first = make_runtime(self.ns)
        second = make_runtime(self.ns)
        first.request_full_sync(include_device_ids=True)
        second.request_full_sync()
        self.assertTrue(first._device_ids_pending)
        self.assertFalse(second._device_ids_pending)
        self.assertIsNot(first._pending_states, second._pending_states)

    async def test_mqtt_payload_shape_and_topic_remain_compatible(self):
        calls = []

        async def publish(_hass, topic, payload, **kwargs):
            calls.append((topic, json.loads(payload), kwargs))

        self.ns["mqtt"] = SimpleNamespace(async_publish=publish)
        source = SimpleNamespace(topic_prefix="lorawan_1/lorawan_1")
        await self.ns["_publish_entity_payload"](
            SimpleNamespace(), source, {"sensor.test": {"state": "on"}}, True
        )
        self.assertEqual(calls[0][0], "lorawan_1/lorawan_1/lorawan_1_bridge_datatoiob/set")
        self.assertEqual(calls[0][1], {
            "version": "1.1.1",
            "entities": {"sensor.test": {"state": "on"}},
            "discovery": True,
        })
        self.assertEqual(calls[0][2], {"qos": 0, "retain": False})

    async def test_mqtt_command_from_worker_thread_is_scheduled_on_event_loop(self):
        handled = []

        async def handle_command(_hass, _source, payload):
            handled.append(payload)

        self.ns["_async_handle_command_safe"] = handle_command

        class FakeHass:
            def __init__(self):
                self.loop = asyncio.get_running_loop()
                self.loop_thread = threading.get_ident()
                self.created = []

            def async_create_task(self, coroutine, *, name):
                self.assert_on_loop_thread()
                task = asyncio.create_task(coroutine, name=name)
                self.created.append(task)
                return task

            def assert_on_loop_thread(self):
                if threading.get_ident() != self.loop_thread:
                    raise AssertionError("task creation crossed the event-loop thread")

        hass = FakeHass()
        source = SimpleNamespace(source="LoRaWAN.1", topic_prefix="lorawan_1/lorawan_1")
        errors = []

        def invoke_from_mqtt_thread():
            try:
                self.ns["_handle_command"](
                    hass,
                    source,
                    json.dumps({"switch.example": "on"}),
                )
            except BaseException as err:  # pragma: no cover - asserted below.
                errors.append(err)

        worker = threading.Thread(target=invoke_from_mqtt_thread)
        worker.start()
        while worker.is_alive():
            await asyncio.sleep(0)
        worker.join()
        self.assertEqual(errors, [])
        await self._wait_until(lambda: len(hass.created) == 1)
        await asyncio.gather(*hass.created)
        self.assertEqual(handled, [{"switch.example": "on"}])


if __name__ == "__main__":
    unittest.main()
