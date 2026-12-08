import base64
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import zlib

from mcp import Client
import error_journal
import mcp_server
import resources
import vps
import worker


def png(color=2):
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
    row = b'\x00\x12' if color == 0 else b'\x00\x12\x34\x56'
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 1, 1, 8, color, 0, 0, 0)) + chunk(b'IDAT', zlib.compress(row)) + chunk(b'IEND', b'')


class Journal(unittest.TestCase):
    def test_concurrent_redacted_events_and_rotation_preserve_totals_and_originals(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {'ATELIER_VPS_ERROR_DIR': temp}), patch.object(error_journal, 'LIMIT', 1024), patch.object(error_journal, 'COPIES', 2):
            root = Path(temp); original = root / 'original-receipt.json'; original.write_text('preserve')
            def write(_):
                return error_journal.record('tool.vps_run', 'api_key=private-value Bearer secret-value https://example.test/?code=human-code', job_ref='default:' + 'a' * 32)
            with ThreadPoolExecutor(max_workers=4) as pool:
                self.assertTrue(all(pool.map(write, range(24))))
            report = error_journal.report()
            self.assertEqual(sum(x['count'] for x in report['lifetime_totals'].values()), 24)
            self.assertLess(report['count'], 24)
            self.assertEqual(original.read_text(), 'preserve')
            for p in root.glob('events.jsonl*'):
                raw = p.read_text()
                for secret in ['private-value', 'secret-value', 'human-code']:
                    self.assertNotIn(secret, raw)
                self.assertEqual(p.stat().st_mode & 0o777, 0o600)

    def test_unsafe_logging_never_changes_the_operation(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {'ATELIER_VPS_ERROR_DIR': temp}):
            p = Path(temp); target = p / 'target'; target.write_text('untouched'); (p / 'events.jsonl').symlink_to(target)
            self.assertIsNone(error_journal.record('tool.vps_run', 'failure'))
            self.assertEqual(target.read_text(), 'untouched')


class Preview(unittest.IsolatedAsyncioTestCase):
    def test_fetch_suggests_only_preview_compatible_pngs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'a-grayscale.png').write_bytes(png(color=0))
            (root / 'b-text.png').write_text('not PNG data')
            (root / '._plot.png').write_bytes(png())
            plot = root / 'plot.png'
            plot.write_bytes(png())
            summary = vps.fetched_summary(root, 4)
            self.assertEqual(summary['preview_images'], [str(plot)])
            self.assertEqual(summary['verified_files'], 4)
            self.assertEqual((root / 'a-grayscale.png').read_bytes(), png(color=0))

    async def test_real_protocol_delivers_png_and_reports_bad_paths_as_text_only(self):
        with tempfile.TemporaryDirectory() as temp, tempfile.TemporaryDirectory() as logs, patch.dict(os.environ, {'ATELIER_VPS_ERROR_DIR': logs}):
            root = Path(temp); image = root / 'good.png'; image.write_bytes(png())
            bad = root / 'bad.png'; bad.write_bytes(png()[:-4] + b'bad!')
            (root / 'grayscale.png').write_bytes(png(color=0))
            link = root / 'linked.png'; link.symlink_to(image)
            async with Client(mcp_server.server) as client:
                result = await client.call_tool('vps_preview', {'project': temp, 'path': 'good.png'})
                self.assertFalse(result.is_error)
                self.assertEqual([x.type for x in result.content], ['image'])
                self.assertEqual(base64.b64decode(result.content[0].data), png())
                for name in ['missing.png', 'bad.png', 'grayscale.png', 'linked.png', '../outside.png', '.ssh/key.png']:
                    result = await client.call_tool('vps_preview', {'project': temp, 'path': name})
                    self.assertFalse(result.is_error)
                    self.assertEqual([x.type for x in result.content], ['text'])
                    self.assertFalse(result.structured_content['ok'])
                    self.assertTrue(result.structured_content['diagnostic_id'])
                errors = await client.call_tool('vps_errors')
                self.assertEqual(errors.structured_content['count'], 6)


class Streaming(unittest.TestCase):
    def test_duplicate_identity_cannot_replace_an_active_reservation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); (root / '.leases').mkdir(); ident = 'a' * 32
            old = root / '.leases' / (ident + '.json'); old.write_text('original admitted reservation')
            values = {'cpus': 1, 'ram_bytes': 64 * 1024**2, 'disk_bytes': 1024, 'ram_source': 'explicit'}
            with patch.object(resources, 'requested', return_value=values), patch.object(resources, 'cpu_capacity', return_value=1), patch.object(resources, 'memory_capacity', return_value=1024**3):
                with self.assertRaisesRegex(ValueError, 'identity already exists'):
                    with resources.reserve(root, ident, {}, lambda: self.fail('duplicate must not reach admission')):
                        self.fail('duplicate reservation admitted')
            self.assertEqual(old.read_text(), 'original admitted reservation')

    def test_upload_drains_ssh_errors_concurrently_and_compresses_complete_source(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); (root / 'source.bin').write_bytes(os.urandom(256 * 1024))
            real = subprocess.Popen
            code = "import sys,json,tarfile,io; q=json.loads(sys.stdin.buffer.readline()); sys.stderr.write('x'*131072); sys.stderr.flush(); raw=sys.stdin.buffer.read(); t=tarfile.open(fileobj=io.BytesIO(raw)); names=t.getnames(); print(json.dumps({'gzip':raw[:2].hex(),'names':names}))"
            def spawn(_, **kwargs):
                return real([sys.executable, '-c', code], **kwargs)
            with patch.object(vps.subprocess, 'Popen', side_effect=spawn), patch.object(vps.shutil, 'which', return_value=None), patch.object(vps.client_config, 'ssh_options', return_value=[]):
                rc, raw = vps.transport('test', 'run', {'disk_bytes': 1024**2, 'source_complete': True}, source=root, timeout=5)
            value = json.loads(raw)
            self.assertEqual(rc, 0)
            self.assertEqual(value['gzip'], '1f8b')
            self.assertEqual(value['names'], ['source.bin', '.usevps-source-complete'])

    def test_silent_ssh_failure_includes_exit_status_and_operation(self):
        real = subprocess.Popen

        def spawn(_, **kwargs):
            return real([sys.executable, '-c', 'raise SystemExit(255)'], **kwargs)

        with patch.object(vps.subprocess, 'Popen', side_effect=spawn), patch.object(vps.shutil, 'which', return_value=None), patch.object(vps.client_config, 'ssh_options', return_value=[]):
            with self.assertRaisesRegex(RuntimeError, 'SSH run exited with status 255 without a diagnostic'):
                vps.transport('test', 'run', {'disk_bytes': 1024**2}, timeout=5)

    def test_upload_deadline_covers_a_receiver_that_never_reads(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); (root / 'source.bin').write_bytes(os.urandom(256 * 1024)); real = subprocess.Popen; spawned = []
            def spawn(_, **kwargs):
                p = real([sys.executable, '-c', 'import time;time.sleep(30)'], **kwargs); spawned.append(p); return p
            started = time.monotonic()
            with patch.object(vps.subprocess, 'Popen', side_effect=spawn), patch.object(vps.shutil, 'which', return_value=None), patch.object(vps.client_config, 'ssh_options', return_value=[]):
                with self.assertRaises(TimeoutError):
                    vps.transport('test', 'run', {'disk_bytes': 1024**2}, source=root, timeout=.2)
            self.assertLess(time.monotonic() - started, 3)
            self.assertIsNotNone(spawned[0].poll())
            self.assertFalse(any(t.name == 'atelier-source-transfer' and t.is_alive() for t in threading.enumerate()))

    def test_missing_source_completion_is_rejected_before_execution(self):
        for complete, after in [(False, False), (True, False), (True, True)]:
            archive = io.BytesIO()
            with tarfile.open(fileobj=archive, mode='w:gz') as tar:
                tar.addfile(tarfile.TarInfo('source.txt'))
                if complete:
                    tar.addfile(tarfile.TarInfo('.usevps-source-complete'))
                if after:
                    tar.addfile(tarfile.TarInfo('late.txt'))
            archive.seek(0)
            with tempfile.TemporaryDirectory() as temp:
                if complete and not after:
                    worker.extract(archive, Path(temp), require_complete=True)
                    self.assertFalse((Path(temp) / '.usevps-source-complete').exists())
                else:
                    with self.assertRaises(ValueError):
                        worker.extract(archive, Path(temp), require_complete=True)

    def test_missing_receipt_has_an_actionable_refusal(self):
        with patch.object(vps, 'json_request', side_effect=[(0, {'capabilities': {'transfer_budgets': True}}), (1, {'ok': False, 'error': 'job not found or already released'})]):
            with self.assertRaisesRegex(vps.RoutingError, 'already released.*do not resubmit'):
                vps.fetch_plan('test', 'a' * 32, ['stdout.log'])

    def test_wait_on_failed_command_does_not_report_a_fetch_error(self):
        state = {'kind': 'job_wait', 'id': 'a' * 32, 'status': 'failed', 'timed_out': False}
        with patch.object(vps, 'transport', return_value=(0, json.dumps(state).encode())), \
                patch.object(error_journal, 'record') as record:
            self.assertEqual(vps.json_request('test', 'fetch', {'id': state['id'], 'wait_timeout': 0}), (0, state))
            record.assert_not_called()

    def test_only_run_accepts_ascii_json_expansion_of_a_long_command_receipt(self):
        argv = ['true', '🌍' * 16300]
        request = {'argv': argv}
        self.assertLess(len(json.dumps(request, ensure_ascii=False).encode()), 65536)
        receipt = {'id': 'a' * 32, 'status': 'passed', 'argv': argv, 'returncode': 0}
        raw = (json.dumps(receipt) + '\n').encode()
        self.assertGreater(len(raw), 65536)
        with patch.object(vps, 'transport', return_value=(0, raw)):
            self.assertEqual(vps.json_request('test', 'run', request), (0, receipt))
            with self.assertRaisesRegex(ValueError, 'invalid bounded gateway response'):
                vps.json_request('test', 'status')
