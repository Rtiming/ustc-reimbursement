import json
import contextlib
import io
import os
import shlex
import runpy
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
from remote_call import call_remote, check_peer_wifi, ssh_command, wifi_route


class RemoteCallTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Path(tmp.name) / 'targets.json'
        self.profiles = {'windows': {'host': 'office-win', 'tool_root': 'D:/工具 空间/报销'},
                         'mac': {'host': 'office-mac', 'tool_root': '/example/工具 空间/报销'}}
        self.config.write_text(json.dumps(self.profiles), encoding='utf-8')
        self.request = {'method': 'services', 'params': {'query': '报销 & "原话"', 'purpose': 'query'}}

    def test_windows_remote_path_explains_unsupported_characters(self):
        profile = {**self.profiles['windows'], 'tool_root': 'D:/工具 空间/A&B'}
        with self.assertRaisesRegex(ValueError, '特殊字符.*中文和空格'):
            ssh_command(profile, 'windows')

    def test_windows_and_mac_keep_payload_out_of_commands(self):
        for target, launcher in [('windows', 'reimbursement.cmd'), ('mac', 'reimbursement.sh')]:
            with self.subTest(target=target), patch('remote_call.subprocess.run') as run:
                run.return_value = subprocess.CompletedProcess([], 0, b'{"ok":true,"matches":[]}', b'')
                result, code = call_remote(self.config, target, self.request)
                argv = run.call_args.args[0]
                self.assertIn(launcher, argv[-1])
                self.assertIn('StrictHostKeyChecking=yes', argv)
                self.assertNotIn(self.request['params']['query'], argv[-1])
                self.assertEqual(json.loads(run.call_args.kwargs['input']), self.request)
                self.assertEqual((code, result['matches'], result['remote_execution']['state']),
                                 (0, [], 'response_received'))
                run.assert_called_once()

    def test_business_rejection_survives_transport(self):
        receipt = {'ok': False, 'error_code': 'case_mismatch', 'system_write': False}
        with patch('remote_call.subprocess.run', return_value=subprocess.CompletedProcess(
                [], 2, json.dumps(receipt).encode(), b'')):
            result, code = call_remote(self.config, 'mac', self.request)
        self.assertEqual(code, 2)
        self.assertEqual(result['error_code'], 'case_mismatch')
        self.assertEqual(result['remote_execution']['state'], 'response_received')

    def test_mac_forwards_explicit_browser_binding_before_call(self):
        binding = {'backend': 'edge_native_messaging',
                   'tab_namespace': 'edge-native-messaging:' + 'a' * 32 + ':' + 'b' * 32,
                   'window_id': '123456'}
        with patch('remote_call.subprocess.run', return_value=subprocess.CompletedProcess(
                [], 0, b'{"ok":true}', b'')) as run:
            result, code = call_remote(self.config, 'mac', self.request, browser_binding=binding)
        args = shlex.split(run.call_args.args[0][-1])
        self.assertEqual(args[2:], ['--browser-backend', binding['backend'], '--tab-namespace',
                         binding['tab_namespace'], '--window-id', binding['window_id'],
                         'call', '--input', '/dev/stdin'])
        self.assertEqual(result['remote_execution']['browser_binding'], binding)
        self.assertEqual(json.loads(run.call_args.kwargs['input']), self.request)
        self.assertEqual(code, 0)
        run.assert_called_once()

    def test_cli_forwards_browser_flags_to_remote_owner(self):
        namespace = 'edge-native-messaging:' + 'a' * 32 + ':' + 'b' * 32
        argv = ['assistant.py', '--browser-backend', 'edge_native_messaging',
                '--tab-namespace', namespace, '--window-id', '123', 'remote', 'mac']
        with patch.object(sys, 'argv', argv), patch('remote_call.call_remote',
                return_value=({'ok': True}, 0)) as call, contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as ended:
                runpy.run_path(str(ROOT / 'assistant.py'), run_name='__main__')
        self.assertEqual(ended.exception.code, 0)
        self.assertEqual(call.call_args.kwargs['browser_binding'], {
            'backend': 'edge_native_messaging', 'tab_namespace': namespace, 'window_id': '123'})

    def test_invalid_binding_cannot_dispatch_or_fall_back(self):
        native = {'backend': 'edge_native_messaging',
                  'tab_namespace': 'edge-native-messaging:' + 'a' * 32 + ':' + 'b' * 32,
                  'window_id': '123'}
        cases = [('windows', native), ('mac', {}), ('mac', {**native, 'window_id': '1; echo bad'}),
                 ('mac', {**native, 'tab_namespace': 'old-namespace'}),
                 ('mac', {**native, 'backend': None}), ('mac', {**native, 'window_id': None})]
        for target, binding in cases:
            with self.subTest(target=target, binding=binding), patch('remote_call.subprocess.run') as run:
                result, code = call_remote(self.config, target, self.request, browser_binding=binding)
            self.assertEqual((code, result['error_code'], result['remote_execution']['state']),
                             (2, 'invalid_request', 'not_dispatched'))
            run.assert_not_called()

    def test_windows_via_mac_preserves_windows_delivery_state(self):
        self.profiles['windows'] = {'route': 'mac-wifi', 'mac_tool_root': '/example/中转 目录'}
        self.profiles['mac'].update(route='wifi', wifi_ipv4='192.0.2.9', host_key_alias='trusted-mac')
        self.config.write_text(json.dumps(self.profiles), encoding='utf-8')
        req = {'method': 'capabilities', 'params': {'intent': 'finance'}}
        for state, os_name, transport_code, expected_code in [
            ('response_received', 'win32', 0, 0), ('not_dispatched', None, 2, 2),
            ('result_unknown', None, 2, 2), ('response_received', 'darwin', 0, 2),
        ]:
            with self.subTest(state=state, platform=os_name):
                inner = {'ok': transport_code == 0, 'remote_execution': {'state': state, 'method': 'capabilities',
                         'target': 'windows', 'route': 'wifi', 'interface': 'en7'}, 'platform': {'os': os_name}}
                completed = subprocess.CompletedProcess([], transport_code, json.dumps(inner).encode(), b'')
                with patch('remote_call.wifi_route', return_value=('wifi0','192.0.2.1')), patch(
                        'remote_call.subprocess.run', return_value=completed) as run:
                    result, code = call_remote(self.config, 'windows', req)
                self.assertEqual(code, expected_code)
                self.assertEqual(run.call_args.args[0][-2], 'office-mac')
                self.assertIn('remote windows --windows-receiver --input -', run.call_args.args[0][-1])
                self.assertEqual(json.loads(run.call_args.kwargs['input']), req)
                self.assertEqual(result['remote_execution']['via_interface'], 'wifi0')
                if os_name == 'darwin':
                    self.assertEqual(result['error_code'], 'invalid_remote_receipt')
                else:
                    self.assertEqual(result['remote_execution']['state'], state)

    @patch('remote_call.sys.platform', 'darwin')
    def test_mac_requires_pairing_and_calls_the_existing_windows_tool(self):
        self.profiles['windows'].update({'host': 'paired-user@office-win', 'route': 'wifi',
                                        'wifi_ipv4': '192.0.2.8', 'host_key_alias': 'trusted-win'})
        self.config.write_text(json.dumps(self.profiles), encoding='utf-8')
        with patch('remote_call.wifi_route', return_value=('en7','192.0.2.9')), patch('remote_call.subprocess.run') as run:
            result, code = call_remote(self.config, 'windows', self.request, windows_receiver=True)
            run.assert_not_called()
        self.assertEqual((code, result['error_code'], result['remote_execution']['state']),
                         (2, 'windows_receiver_unpaired', 'not_dispatched'))
        paired = self.config.parent / 'windows-reimbursement'
        paired.mkdir()
        for name in ('identity', 'known_hosts'):
            (paired / name).write_text('synthetic')
        with patch('remote_call.wifi_route', return_value=('en7','192.0.2.9')), patch(
                'remote_call.subprocess.run', return_value=subprocess.CompletedProcess(
                    [], 255, b'', b'Permission denied (publickey).')) as run:
            result, code = call_remote(self.config, 'windows', self.request, windows_receiver=True)
        argv = run.call_args.args[0]
        self.assertEqual((code, result['error_code'], result['remote_execution']['state']),
                         (2, 'ssh_authentication_failed', 'not_dispatched'))
        self.assertEqual(argv[-3:-1], ['--', 'paired-user@office-win'])
        self.assertEqual(argv[-1], ssh_command({'host':'office-win', 'tool_root':'D:/工具 空间/报销'}, 'windows')[0][-1])
        self.assertIn('IdentityAgent=none', argv)
        self.assertIn('IdentitiesOnly=yes', argv)
        self.assertIn('IdentityFile=none', argv)
        self.assertEqual(argv[argv.index('-i') + 1], str(paired / 'identity'))
        self.assertEqual(argv[argv.index('-F') + 1], '/dev/null')
        run.assert_called_once()

    def test_original_job_status_receipt_and_optional_deadline(self):
        with patch('remote_call.subprocess.run', return_value=subprocess.CompletedProcess(
                [], 0, b'{"status":"queued","job_id":"old"}', b'')) as run:
            result, code = call_remote(self.config, 'mac', {'method': 'result', 'params': {'job_id': 'old'}}, 90)
        self.assertEqual(run.call_args.kwargs['timeout'], 90)
        self.assertEqual((result['status'], result['job_id'], code), ('queued', 'old', 0))

    def test_authentication_and_connection_fail_before_dispatch(self):
        cases = [('user@host: Permission denied (publickey).', 'ssh_authentication_failed'),
                 ('ssh: connect to host example port 22: Connection timed out', 'ssh_connect_timeout'),
                 ('Host key verification failed.', 'ssh_host_key_rejected')]
        for error, expected in cases:
            with self.subTest(error=expected), patch('remote_call.subprocess.run', return_value=
                    subprocess.CompletedProcess([], 255, b'', error.encode())) as run:
                result, code = call_remote(self.config, 'windows', self.request)
                self.assertEqual((code, result['error_code'], result['remote_execution']['state']),
                                 (2, expected, 'not_dispatched'))
                run.assert_called_once()

    def test_interrupted_write_keeps_recovery_ids_and_is_not_replayed(self):
        request = {'method': 'enqueue', 'params': {'case_id': 'synthetic', 'request_id': 'same-id'}}
        failures = [subprocess.CompletedProcess([], 255, b'', b'Connection closed by remote host'),
                    subprocess.CompletedProcess([], 1, b'incomplete', b''),
                    subprocess.TimeoutExpired('ssh', 120)]
        for item in failures:
            with self.subTest(item=type(item)), patch('remote_call.subprocess.run', side_effect=[item]) as run:
                result, code = call_remote(self.config, 'windows', request)
                self.assertEqual(code, 2)
                info = result['remote_execution']
                self.assertEqual((info['state'], info['case_id'], info['request_id'], info['target']),
                                 ('result_unknown', 'synthetic', 'same-id', 'windows'))
                run.assert_called_once()

    def test_invalid_method_or_profile_stops_locally(self):
        with patch('remote_call.subprocess.run') as run:
            self.assertEqual(call_remote(self.config, 'mac', self.request, -1)[0]['error_code'], 'invalid_request')
            for request in [None, {'method': 'shell'}, {'method': 'cases', 'params': 'wrong'}]:
                self.assertEqual(call_remote(self.config, 'mac', request)[0]['error_code'], 'invalid_request')
            for profile in [{'host': '-oBad', 'tool_root': 'D:/X'},
                            {'host': 'test', 'tool_root': 'D:/x"&echo'},
                            {'host': 'test', 'tool_root': '../other'}]:
                with self.assertRaises(ValueError):
                    ssh_command(profile, 'windows')
            run.assert_not_called()

    def test_wifi_binds_registered_address_and_preserves_peer_key(self):
        profile = {**self.profiles['mac'], 'route': 'wifi', 'wifi_ipv4': '192.0.2.8',
                   'host_key_alias': 'trusted-mac'}
        with patch('remote_call.wifi_route', return_value=('wifi0', '192.0.2.9')):
            args, info = ssh_command(profile, 'mac')
        self.assertIn('Hostname=192.0.2.8', args)
        self.assertIn('HostKeyAlias=trusted-mac', args)
        self.assertIn('ProxyCommand=none', args)
        self.assertEqual(args[args.index('-b') + 1], '192.0.2.9')
        self.assertEqual(info['interface'], 'wifi0')

    @patch('remote_call.sys.platform', 'linux')
    def test_wifi_rejects_wired_and_relay_routes(self):
        for route in [{'dev': 'wired0', 'prefsrc': '192.0.2.9'}, {'dev': 'wifi0', 'gateway': '192.0.2.1'}]:
            with patch('remote_call.subprocess.run', return_value=subprocess.CompletedProcess(
                    [], 0, json.dumps([route]).encode(), b'')), patch.object(Path, 'is_dir', return_value=False):
                with self.assertRaises(ValueError):
                    wifi_route('192.0.2.8')
        with patch('remote_call.subprocess.run', return_value=subprocess.CompletedProcess(
                [], 0, b'pong from device via DERP(example) in 1ms', b'')):
            with self.assertRaises(ValueError):
                check_peer_wifi('100.64.0.1', '192.0.2.8')

    @patch('remote_call.sys.platform', 'darwin')
    def test_mac_to_windows_binds_the_wireless_source(self):
        route = b'   route to: 192.0.2.8\n  interface: en7\n      flags: <UP,HOST,DONE,LLINFO,IFSCOPE>\n'
        ports = b'Hardware Port: Ethernet\nDevice: en0\n\nHardware Port: Wi-Fi\nDevice: en7\n'
        results = [subprocess.CompletedProcess([], 0, data, b'') for data in (route, ports, b'192.0.2.9\n')]
        profile = {**self.profiles['windows'], 'route': 'wifi', 'wifi_ipv4': '192.0.2.8',
                   'host_key_alias': 'trusted-windows'}
        with patch('remote_call.subprocess.run', side_effect=results) as run:
            argv, info = ssh_command(profile, 'windows')
        self.assertEqual((info['interface'], argv[argv.index('-b') + 1]), ('en7', '192.0.2.9'))
        self.assertIn('HostKeyAlias=trusted-windows', argv)
        self.assertEqual([item.args[0] for item in run.call_args_list], [
            ['/sbin/route', '-n', 'get', '-inet', '192.0.2.8'],
            ['/usr/sbin/networksetup', '-listallhardwareports'],
            ['/usr/sbin/ipconfig', 'getifaddr', 'en7'],
        ])

    @patch('remote_call.sys.platform', 'darwin')
    def test_mac_refuses_other_interfaces_and_indirect_routes(self):
        ports = b'Hardware Port: Ethernet\nDevice: en0\n\nHardware Port: Wi-Fi\nDevice: en7\n'
        for interface, flags, checks in [('en7', 'UP,GATEWAY', 1), ('utun2', 'UP,HOST', 2),
                                         ('en0', 'UP,HOST', 2), ('en7', 'UP,REJECT', 1)]:
            route = f'  interface: {interface}\n      flags: <{flags}>\n'.encode()
            checks_output = [subprocess.CompletedProcess([], 0, data, b'') for data in (route, ports)]
            with self.subTest(interface=interface, flags=flags), patch('remote_call.subprocess.run',
                    side_effect=checks_output) as run:
                with self.assertRaises(ValueError):
                    wifi_route('192.0.2.8')
                self.assertEqual(run.call_count, checks)

    def test_formal_call_accepts_bom_from_file_and_stdin(self):
        data = b'\xef\xbb\xbf' + json.dumps({'method': 'guide', 'params': {'topic': 'quickstart'}}).encode()
        f = self.config.with_name('request.json')
        f.write_bytes(data)
        cmd = [sys.executable, str(ROOT / 'assistant.py'), 'call', '--input']
        for source in ['-', str(f)]:
            response = subprocess.run([*cmd, source], input=data, capture_output=True, timeout=20, check=True)
            self.assertEqual(json.loads(response.stdout)['topic'], 'quickstart')

    @unittest.skipUnless(os.name == 'nt', '需要Windows原生cmd启动器')
    def test_windows_command_reads_real_stdin(self):
        profile = {**self.profiles['windows'], 'tool_root': str(ROOT)}
        args, _ = ssh_command(profile, 'windows')
        proc = subprocess.run(args[-1], input=json.dumps(self.request).encode(), capture_output=True,
                              timeout=30, check=True)
        self.assertEqual(json.loads(proc.stdout)['query'], self.request['params']['query'])


if __name__ == '__main__':
    unittest.main()
