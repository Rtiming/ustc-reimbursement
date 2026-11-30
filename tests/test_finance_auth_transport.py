"""Platform selection stays bound to the existing browser; never fall back on failure."""
import importlib
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import finance_auth as auth
import finance_auth_transport as transport


class AuthTransportTests(unittest.TestCase):
    def test_legacy_import_keeps_the_same_consumer_and_configuration(self):
        legacy = importlib.import_module('windows_finance_auth')
        self.assertIs(legacy, auth)
        self.assertIs(legacy.consume, auth.consume)
        self.assertIs(legacy.configuration, auth.configuration)

    def test_windows_uses_verified_pipe_and_original_host_pid(self):
        bridge = dict(ready=True, synthetic_profile=False, auth_pipe_name='fixture-pipe',
                      host_pid=123, auth_transport_alive=True, auth_pipe_acl_verified=True)
        packet = {'synthetic': True}
        with patch.object(transport, 'mac_mode', return_value=False), \
             patch.object(transport, 'status', return_value=bridge), \
             patch('windows_auth_pipe.call', return_value={'state': 'fixture'}) as call:
            self.assertEqual(transport.bridge_status(), bridge)
            self.assertTrue(transport.transport_ready(bridge))
            self.assertEqual(transport.memory_call(bridge, packet), {'state': 'fixture'})
            call.assert_called_once_with('fixture-pipe', 123, packet)
            for field in ['ready', 'auth_transport_alive', 'auth_pipe_acl_verified']:
                self.assertFalse(transport.transport_ready({**bridge, field: False}))
            self.assertFalse(transport.transport_ready({**bridge, 'synthetic_profile': True}))

    def test_mac_binding_failure_never_selects_windows_or_another_window(self):
        binding = {'tab_id_namespace': 'fixture-epoch', 'expected_window_id': '7'}
        with patch.object(transport, 'mac_mode', return_value=True), \
             patch('finance_backend.mac_target', return_value=binding), \
             patch('mac_edge_bridge._target', side_effect=ValueError('binding drift')) as target, \
             patch.object(transport, 'status') as windows:
            with self.assertRaisesRegex(ValueError, 'binding drift'):
                transport.bridge_status()
            target.assert_called_once_with('0', **binding)
            windows.assert_not_called()

    def test_mac_socket_preserves_host_and_transport_failure(self):
        bridge = dict(ready=True, auth_socket_path='/fixture/private.sock', host_pid=456,
                      auth_transport_alive=True, auth_pipe_acl_verified=True)
        with patch.object(transport, 'mac_mode', return_value=True), \
             patch('mac_auth_socket.call', side_effect=OSError('fixture failure')) as call:
            self.assertTrue(transport.transport_ready(bridge))
            with self.assertRaises(OSError):
                transport.memory_call(bridge, {'synthetic': True})
            call.assert_called_once_with('/fixture/private.sock', 456, {'synthetic': True})
