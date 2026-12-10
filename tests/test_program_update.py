import contextlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import program_update
from scripts.program_files import program_files


ROOT = Path(__file__).resolve().parents[1]


class ProgramUpdateTests(unittest.TestCase):
    def test_package_has_base_and_optional_programs(self):
        base = {path: data for path, data, _ in program_files(ROOT, 'test-node')}
        complete = {path: data for path, data, _ in program_files(ROOT, 'test-node', mail=True, renew=True)}
        self.assertEqual(set(complete) - set(base), {
            '/opt/la-portal/renew.py', '/opt/la-portal/weekly.py', '/opt/la-portal/mail_test.py',
        })
        self.assertIn(b'test-node/xray-main', base['/opt/la-portal/init-new-v1.py'])
        self.assertTrue(all(path.startswith(('/opt/', '/root/', '/usr/local/sbin/')) for path in complete))
        self.assertIn('/opt/la-portal/scripts/program_update.py', base)

    @unittest.skipUnless(sys.platform == 'linux', 'Production file changes require Linux')
    def test_failed_update_restores_existing_program(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            first, second = folder/'first', folder/'second'
            before, after = ('file', b'before', 0o600), ('file', b'after', 0o600)
            program_update.write_target(first, before)
            original_write = program_update.write_target

            def fail_second(path, value):
                if path == second:
                    raise OSError('synthetic failure')
                original_write(path, value)

            with patch.object(program_update, 'STATE', folder), \
                 patch.object(program_update, 'INSTALL_LOCK', folder/'lock'), \
                 patch.object(program_update, 'locks', contextlib.nullcontext), \
                 patch.object(program_update, 'write_target', side_effect=fail_second):
                with self.assertRaisesRegex(RuntimeError, 'rolled-back'):
                    program_update.apply({first: (before, after), second: (None, after)}, 'public', 'abcdef', {})
            self.assertEqual(first.read_bytes(), b'before')
            self.assertFalse(second.exists())
            self.assertFalse((folder/'program-version.json').exists())
