import pathlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import install_bbr as bbr


class TestFreshBBR(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        paths = {name: pathlib.Path(temp.name) / name
                 for name in ('CURRENT', 'AVAILABLE', 'SYSCTL', 'MODULE')}
        swap = patch.multiple(bbr, **paths)
        swap.start()
        self.addCleanup(swap.stop)
        bbr.CURRENT.write_text('cubic\n')
        bbr.AVAILABLE.write_text('cubic reno bbr\n')
        quiet = patch('builtins.print')
        quiet.start()
        self.addCleanup(quiet.stop)

    def test_new_install_and_restore(self):
        state = bbr.configure()
        self.assertTrue(state['managed'])
        self.assertEqual(bbr.CURRENT.read_text().strip(), 'bbr')
        self.assertEqual(bbr.MODULE.read_text(), 'tcp_bbr\n')
        self.assertIn('tcp_congestion_control = bbr', bbr.SYSCTL.read_text())
        self.assertNotIn('qdisc', bbr.SYSCTL.read_text())
        self.assertFalse(bbr.configure()['managed'])
        bbr.restore(state)
        self.assertEqual(bbr.CURRENT.read_text().strip(), 'cubic')
        self.assertFalse(bbr.MODULE.exists())
        self.assertFalse(bbr.SYSCTL.exists())

    def test_existing_bbr_untouched(self):
        bbr.CURRENT.write_text('bbr')
        bbr.restore(bbr.configure())
        self.assertEqual(bbr.CURRENT.read_text(), 'bbr')
        self.assertFalse(bbr.SYSCTL.exists())

    def test_existing_dropin_not_overwritten(self):
        bbr.MODULE.write_text('custom')
        self.assertFalse(bbr.configure()['managed'])
        self.assertFalse(bbr.SYSCTL.exists())
        self.assertEqual(bbr.MODULE.read_text(), 'custom')
        self.assertEqual(bbr.CURRENT.read_text().strip(), 'cubic')

    def test_missing_or_unavailable_module(self):
        bbr.AVAILABLE.write_text('cubic')
        for error in (FileNotFoundError(), subprocess.CalledProcessError(1, 'modprobe'), None):
            with patch.object(subprocess, 'run', side_effect=error):
                self.assertFalse(bbr.configure()['managed'])
                self.assertFalse(bbr.SYSCTL.exists())

    def test_loadable_module(self):
        bbr.AVAILABLE.write_text('cubic')
        with patch.object(subprocess, 'run', side_effect=lambda *a, **k:
                          bbr.AVAILABLE.write_text('cubic bbr')) as runner:
            self.assertTrue(bbr.configure()['managed'])
            self.assertEqual(runner.call_args.args[0], ['modprobe', 'tcp_bbr'])

    def test_read_only_sysctl(self):
        with patch.object(pathlib.Path, 'write_text', side_effect=PermissionError()):
            self.assertFalse(bbr.configure()['managed'])
        self.assertFalse(bbr.MODULE.exists())
        self.assertFalse(bbr.SYSCTL.exists())

    def test_rollback_respects_later_edits(self):
        state = bbr.configure()
        bbr.SYSCTL.write_text('user change')
        bbr.restore(state)
        self.assertEqual(bbr.SYSCTL.read_text(), 'user change')

    def test_verify_reports_each_listener(self):
        row = 'LISTEN 0 4096 *:{} *:* users:(("xray",pid=758,fd=7))\n\t {} cwnd:10\n'
        with patch.object(subprocess, 'check_output', side_effect=[
                row.format(443, 'bbr'), row.format(8443, 'cubic')]):
            self.assertEqual(bbr.verify(), {'443': 'bbr', '8443': 'cubic'})
        with patch.object(subprocess, 'check_output', side_effect=[
                FileNotFoundError(), row.replace('xray', 'another')]):
            self.assertEqual(bbr.verify(), {'443': 'unknown', '8443': 'unknown'})
