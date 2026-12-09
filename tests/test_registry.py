"""Verify device grouping and the single entity traversal per request."""
from collections.abc import Mapping
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from test_security import load_nodes


class RegistryTests(unittest.TestCase):
    def test_device_config_entry_ids_uses_current_api(self):
        ns = load_nodes('registry.py', {'_device_config_entry_ids'}, {})

        device = SimpleNamespace(
            config_entry_id='current-entry',
            config_entries={'legacy-entry'},
        )

        self.assertEqual(
            ns['_device_config_entry_ids'](device),
            ('current-entry',),
        )

    def test_device_config_entry_ids_supports_legacy_api(self):
        ns = load_nodes('registry.py', {'_device_config_entry_ids'}, {})

        device = SimpleNamespace(config_entries={'legacy-a', 'legacy-b'})

        self.assertEqual(
            set(ns['_device_config_entry_ids'](device)),
            {'legacy-a', 'legacy-b'},
        )

    def test_device_entries_iterates_current_registry_collection(self):
        entries = [SimpleNamespace(id='a'), SimpleNamespace(id='b')]
        ns = load_nodes('registry.py', {'_device_entries'}, {'Mapping': Mapping})

        self.assertEqual(
            ns['_device_entries'](SimpleNamespace(devices=entries)),
            entries,
        )

    def test_device_entries_supports_legacy_mapping(self):
        entries = {key: SimpleNamespace(id=key) for key in ('a', 'b')}
        ns = load_nodes('registry.py', {'_device_entries'}, {'Mapping': Mapping})

        self.assertEqual(
            ns['_device_entries'](SimpleNamespace(devices=entries)),
            list(entries.values()),
        )

    def test_index_preserves_grouping_across_sources(self):
        entities = Mock()
        entities.values.return_value = [
            SimpleNamespace(device_id='a', entity_id='light.a'),
            SimpleNamespace(device_id='b', entity_id='light.b'),
            SimpleNamespace(device_id=None, entity_id='light.helper'),
        ]
        devices = {key: SimpleNamespace(id=key) for key in ('a', 'b', 'empty')}
        sources = [SimpleNamespace(
            entry_id=key, title=key, source=key, topic_prefix=key, label='ToIob',
            periodic_interval_minutes=10,
        ) for key in ('one', 'two')]
        seen = []

        def device_payload(hass, source, device, group):
            seen.append((source.entry_id, device.id, [e.entity_id for e in group]))
            return {'name': device.id, 'entity_count': len(group)}

        ns = load_nodes('registry.py', {'integration_payload'}, {
            'dr': SimpleNamespace(async_get=lambda _: SimpleNamespace(
                devices=devices,
                async_get_devices=lambda: list(devices.values()),
            )),
            'er': SimpleNamespace(async_get=lambda _: SimpleNamespace(entities=entities)),
            'source_configs': lambda _: sources,
            '_matches_source': lambda *args: True,
            '_device_payload': device_payload,
            '_device_entries': lambda registry: registry.async_get_devices(),
        })
        result = ns['integration_payload'](None)
        entities.values.assert_called_once_with()
        self.assertEqual(seen, [
            ('one', 'a', ['light.a']), ('one', 'b', ['light.b']),
            ('two', 'a', ['light.a']), ('two', 'b', ['light.b']),
        ])
        self.assertEqual([s['entity_count'] for s in result['sources']], [2, 2])
