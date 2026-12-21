"""Test the actual ZIP's installer with a temporary firmware tree and service."""

from contextlib import redirect_stdout
import importlib.util
import io
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import build_package as build


AUX = 'fan_generic.py'
TOP = 'purifier.py'
STOCK = build.stock_modules()


class DeployTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        output_dir = Path(cls.tmp.name)
        with ZipFile(build.build(output_dir)) as archive:
            archive.extractall(cls.tmp.name)
        cls.bundle = output_dir / build.PACKAGE
        spec = importlib.util.spec_from_file_location(
            'deploy', build.ROOT / 'u1-fans-deploy.py')
        cls.deploy = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.deploy)
        cls.patched = {name: (cls.bundle / build.EXTRAS / name).read_bytes()
                       for name in (AUX, TOP)}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.extras = self.work / 'extras'
        self.extras.mkdir()
        self.backup = self.work / 'u1-purifier-override'
        self.flag = self.work / '.debug'
        self.events = []
        self.pid = 3000
        self.state = 'ready'
        self.job = 'standby'
        self.sd_active = False
        self.output = io.StringIO()
        service_script = self.work / 'S60klipper'
        service_script.touch(mode=0o755)
        self.version = self.work / 'VERSION'
        self.version.write_text('2.2.0\n')
        self.full_version = self.work / 'FULLVERSION'
        self.full_version.write_text(build.BUILD + '\n')
        self.write_modules(STOCK)

        self.enterContext(redirect_stdout(self.output))
        self.enterContext(patch.object(self.deploy.os, 'geteuid', return_value=0))
        self.enterContext(patch.object(self.deploy.time, 'sleep'))
        self.enterContext(patch.multiple(
            self.deploy, EXTRAS=self.extras, SERVICE=service_script,
            VERSION=self.version, FULL_VERSION=self.full_version,
            BACKUP_DIR=self.backup, OVERLAY_FLAG=self.flag,
            api=self.query, service=self.service, read_pid=lambda: self.pid,
        ))

    def query(self, path):
        if path == '/server/info':
            return {'klippy_state': self.state}
        if path == '/printer/objects/query?print_stats=state&virtual_sdcard=is_active':
            return {'status': {'print_stats': {'state': self.job},
                               'virtual_sdcard': {'is_active': self.sd_active}}}
        raise AssertionError(path)

    def service(self, action):
        self.events.append(action)
        if action == 'start':
            self.pid += 1
            self.state = 'ready'

    def write_modules(self, modules):
        for name, data in modules.items():
            (self.extras / name).write_bytes(data)

    def modules(self):
        return {name: (self.extras / name).read_bytes() for name in STOCK}

    def test_embedded_payloads_and_previous_top_cover_are_exact(self):
        self.assertEqual(self.deploy.payloads('stock', STOCK), STOCK)
        self.assertEqual(self.deploy.payloads('patched', STOCK), self.patched)
        rebuilt = runpy.run_path(str(self.bundle / 'u1-fans-deploy.py'))
        self.assertEqual(rebuilt['payloads']('stock', STOCK), STOCK)
        self.assertEqual(rebuilt['payloads']('patched', STOCK), self.patched)
        top_only = runpy.run_path(str(build.ROOT / 'u1-purifier-deploy-2.2.0.262.py'))
        self.assertEqual(self.patched[TOP], top_only['payload']())
        self.assertFalse((self.bundle / build.EXTRAS / 'fan.py').exists())

    def test_check_reports_existing_top_patch_and_is_read_only(self):
        self.write_modules({TOP: self.patched[TOP]})
        self.deploy.run('check')
        self.assertIn('purifier.py  补丁已安装', self.output.getvalue())
        self.assertIn('检查通过，可以安装', self.output.getvalue())
        self.assertFalse(self.flag.exists())
        self.assertFalse(self.backup.exists())
        self.assertEqual(self.events, [])

    def test_fresh_install_backups_old_top_file_and_restarts_once(self):
        (self.extras / AUX).chmod(0o640)
        self.deploy.run('install')
        self.assertEqual(self.modules(), self.patched)
        self.assertEqual((self.extras / AUX).stat().st_mode & 0o777, 0o640)
        self.assertEqual(self.events, ['stop', 'start'])
        self.assertTrue(self.flag.is_file())
        self.assertEqual((self.backup / self.deploy.TOP_BACKUP_NAME).read_bytes(),
                         STOCK[TOP])
        self.deploy.run('install')
        self.assertEqual(self.events, ['stop', 'start'])

    def test_install_with_top_patch_writes_only_auxiliary_module(self):
        self.write_modules({TOP: self.patched[TOP]})
        target = self.extras / TOP
        before = target.stat()
        self.deploy.run('install')
        self.assertEqual(self.modules(), self.patched)
        self.assertEqual((target.stat().st_ino, target.stat().st_mtime_ns),
                         (before.st_ino, before.st_mtime_ns))

    def test_retry_from_auxiliary_only_installs_top_cover(self):
        self.write_modules({AUX: self.patched[AUX]})
        original_inode = (self.extras / AUX).stat().st_ino
        self.deploy.run('install')
        self.assertEqual(self.modules(), self.patched)
        self.assertEqual((self.extras / AUX).stat().st_ino, original_inode)

    def test_rollback_auxiliary_leaves_top_cover_in_place(self):
        self.write_modules(self.patched)
        target = self.extras / TOP
        before = target.stat()
        self.deploy.run('rollback-aux')
        self.assertEqual(self.modules(), {AUX: STOCK[AUX], TOP: self.patched[TOP]})
        self.assertEqual((target.stat().st_ino, target.stat().st_mtime_ns),
                         (before.st_ino, before.st_mtime_ns))
        self.assertEqual(self.events, ['stop', 'start'])

    def test_rollback_all_can_recover_a_failed_klipper_start(self):
        self.write_modules(self.patched)
        self.state = 'error'
        self.deploy.run('rollback-all')
        self.assertEqual(self.modules(), STOCK)
        self.assertEqual(self.events, ['stop', 'start'])

    def test_unexpected_build_does_not_write(self):
        self.full_version.write_text('2.2.0.263_20261207151246\n')
        with self.assertRaises(self.deploy.DeployError):
            self.deploy.run('install')
        self.assertEqual(self.modules(), STOCK)
        self.assertFalse(self.flag.exists())
        self.assertEqual(self.events, [])

    def test_unknown_hash_does_not_overwrite_the_top_cover(self):
        modified = STOCK[TOP] + b'\n# other changes\n'
        self.write_modules({TOP: modified})
        with self.assertRaisesRegex(self.deploy.DeployError, 'SHA-256'):
            self.deploy.run('install')
        self.assertEqual(self.modules(), {AUX: STOCK[AUX], TOP: modified})
        self.assertEqual(self.events, [])

    def test_active_or_paused_jobs_prevent_writes(self):
        for job, sd_active in [('printing', True), ('paused', False), ('standby', True)]:
            with self.subTest(job=job, sd_active=sd_active):
                self.job = job
                self.sd_active = sd_active
                with self.assertRaises(self.deploy.DeployError):
                    self.deploy.run('install')
        self.assertEqual(self.modules(), STOCK)
        self.assertEqual(self.events, [])

    def test_interrupted_file_replacement_restores_the_already_written_file(self):
        replace = self.deploy.os.replace

        def fail_at_top(source, target):
            if target == self.extras / TOP:
                raise OSError('mock write failure')
            return replace(source, target)

        with patch.object(self.deploy.os, 'replace', side_effect=fail_at_top):
            with self.assertRaisesRegex(OSError, 'mock write failure'):
                self.deploy.run('install')
        self.assertEqual(self.modules(), STOCK)
        self.assertEqual(self.events, ['stop', 'start'])
        self.assertEqual(list(self.extras.glob('.u1-fan-*')), [])


if __name__ == '__main__':
    unittest.main()
