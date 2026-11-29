import contextlib
import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import client_config
import vps
from scripts.install import timeout_setting
from ops.render_compose import bindings
from scripts.checks import ssh_frontends


class ClientConfigurationTests(unittest.TestCase):
    def test_request_limit_counts_the_encoded_line_before_starting_ssh(self):
        request = {'argv': ['']}
        padding = 65536 - len(json.dumps(request).encode()) - 1
        request['argv'][0] = 'x' * padding
        encoded = vps.request_line(request)
        self.assertEqual(len(encoded), 65536)
        self.assertTrue(encoded.endswith(b'\n'))
        self.assertEqual(json.loads(encoded), request)
        for text in ('x' * (padding + 1), '\u00e9' * 11000):
            with self.subTest(unicode=text.startswith('\u00e9')), \
                    patch.object(vps.subprocess, 'Popen') as start, \
                    self.assertRaisesRegex(ValueError, '64 KiB.*source files'):
                vps.transport('worker', 'plan', {'argv': [text]})
            start.assert_not_called()

    def test_result_previews_ignore_mac_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'plot.png').write_bytes(b'server plot fixture')
            (root / '._plot.png').write_bytes(b'AppleDouble metadata')
            self.assertEqual(vps.fetched_summary(root, 1)['preview_images'], [str(root / 'plot.png')])

    def test_receiving_budget_covers_large_filesystem_allocations(self):
        for block in (4096, 1024 ** 2):
            with self.subTest(block=block), tempfile.TemporaryDirectory() as root, \
                    patch.object(vps.os, 'statvfs', return_value=SimpleNamespace(f_bsize=block)):
                budget = {'files': 118, 'directories': 16, 'disk_bytes': 20 * 1024 ** 2}
                required = vps.receiving_disk_bytes(budget, root)
                self.assertGreaterEqual(required, 274 * block)
                self.assertGreaterEqual(required, budget['disk_bytes'])
        with tempfile.TemporaryDirectory() as root:
            for count in (True, -1, 0, 10001, '3'):
                with self.subTest(count=count), self.assertRaisesRegex(ValueError, 'file count'):
                    vps.receiving_disk_bytes({'files': count, 'disk_bytes': 1}, root)
            for count in (True, -1, '3'):
                with self.subTest(count=count), self.assertRaisesRegex(ValueError, 'directory count'):
                    vps.receiving_disk_bytes({'files': 1, 'directories': count, 'disk_bytes': 1}, root)

    def test_slow_result_fetch_keeps_the_verified_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            content = b'verified result'
            manifest = {'work/result.txt': {'bytes': len(content), 'sha256': hashlib.sha256(content).hexdigest()}}
            archive = io.BytesIO()
            with tarfile.open(fileobj=archive, mode='w') as tar:
                for name, data in [('manifest.json', json.dumps(manifest).encode()), ('work/result.txt', content)]:
                    member = tarfile.TarInfo(name)
                    member.size = len(data)
                    tar.addfile(member, io.BytesIO(data))

            def slow_transport(host, operation, request, *, output, timeout):
                self.assertEqual((host, operation), ('test-worker', 'fetch'))
                self.assertGreater(timeout, 151)
                self.assertLessEqual(timeout, 3600)
                output.write(archive.getvalue())
                return 0, None

            with patch('sys.argv', ['vps.py', '--server', 'test', 'fetch', 'test:' + 'a' * 32, 'work/result.txt']), \
                    patch.dict(vps.os.environ, {'TASK_WORKSPACE': str(root)}), \
                    patch.object(vps, 'job_target', return_value=({'id': 'test', 'ssh_host': 'test-worker'}, 'a' * 32)), \
                    patch.object(vps, 'fetch_plan', return_value={'bytes': 16 * 1024**2, 'archive_bytes': 17 * 1024**2, 'disk_bytes': 33 * 1024**2}), \
                    patch.object(vps.shutil, 'disk_usage', return_value=SimpleNamespace(total=100 * vps.GIB, free=90 * vps.GIB)), \
                    patch.object(vps, 'transport', side_effect=slow_transport), contextlib.redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(vps.main(), 0)
            result = json.loads(stdout.getvalue())
            self.assertEqual(result['verified_files'], 1)
            self.assertFalse(result['released'])
            self.assertEqual((Path(result['directory']) / 'work/result.txt').read_bytes(), content)

    def test_global_status_alias_keeps_the_whole_fleet(self):
        with patch('sys.argv', ['vps.py', 'status', '--global']), patch.object(
                vps, 'fleet_status', return_value={'ok': True}) as status, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(vps.main(), 0)
            status.assert_called_once_with(None)
        with patch('sys.argv', ['vps.py', '--server', 'one', 'status', '--global']), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                vps.main()

    def test_qa_teardown_selects_only_its_own_ssh_frontends(self):
        listing = '100 1 docker\n101 100 /usr/bin/ssh\n102 101 ssh\n103 1 ssh\n104 1 python\n'
        with patch('scripts.checks.subprocess.check_output', return_value=listing):
            self.assertEqual(ssh_frontends(100), [101, 102])

    def test_binds_stay_on_the_added_volume_and_tools_are_read_only(self):
        values = bindings({'volume_mount': '/mnt/example'})
        self.assertEqual(len(values), 9)
        self.assertEqual(values[0], '/mnt/example/usevps:/workspace')
        self.assertTrue(all(x.endswith(':ro') for x in values[1:]))
        with self.assertRaises(ValueError):
            bindings({'volume_mount': '/'})
        with self.assertRaises(ValueError):
            bindings({'volume_mount': '/mnt/example', 'workspace': '/other-disk'})

    def test_personal_endpoints_and_alias_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / 'config.json'
            file.write_text(json.dumps({'ssh_host': 'my-worker'}))
            with patch.dict(client_config.os.environ, {'ATELIER_VPS_CONFIG': str(file)}, clear=True):
                self.assertEqual(client_config.host(), 'my-worker')
                with patch.dict(client_config.os.environ, {'ATELIER_VPS_HOST': '-oProxyCommand=bad'}):
                    with self.assertRaises(ValueError):
                        client_config.host()

    def test_mcp_timeout_update_preserves_other_configuration(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / 'config.toml'
            file.write_text('model = "existing"\n[mcp_servers.other]\ncommand = "other"\n'
                            '[mcp_servers.atelier-vps]\ncommand = "uv"\ntool_timeout_sec = 60\n'
                            '[profiles.existing]\nmodel = "existing"\n')
            original_other = file.read_text().split('[mcp_servers.atelier-vps]')[0]
            timeout_setting(file)
            timeout_setting(file)
            value = file.read_text()
            self.assertTrue(value.startswith(original_other))
            self.assertEqual(value.count('tool_timeout_sec = 3700'), 1)
            self.assertIn('[profiles.existing]\nmodel = "existing"', value)
