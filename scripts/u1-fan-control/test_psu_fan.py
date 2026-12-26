"""Exercise the PSU profile with the 2.2.0.262 Klipper host modules."""

from collections import defaultdict
from contextlib import redirect_stdout
import importlib.util
import io
from itertools import product
import os
from pathlib import Path
import shlex
import stat
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

import build_package as build


KLIPPY = build.REPOSITORY / 'klippy'
sys.path.insert(0, str(KLIPPY))

from configfile import PrinterConfig
from extras import u1_psu_fan

if importlib.util.find_spec('jinja2') is not None:
    from extras import gcode_macro
else:
    gcode_macro = None


def load_installer(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


with tempfile.TemporaryDirectory() as output:
    build.build_full(Path(output))
    bundle = Path(output) / build.FULL_PACKAGE
    deploy = load_installer('psu_deploy', bundle / build.PSU_INSTALLER)
    combined = load_installer('top_aux_deploy', bundle / 'u1-fans-deploy.py')

PATCHED_MODULE = (KLIPPY / 'extras/heater_fan.py').read_bytes()
STOCK_MODULE, _ = deploy.heater_versions(PATCHED_MODULE)

# These are the two stock power_fan sections. Only the pin differs.
POWER_CONFIG = b"""[heater_fan power_fan]
pin: !PC9
heater: extruder, extruder1, extruder2, extruder3
shutdown_speed: 0
temp_speed_table:
  9999, 260, 1, 3, 1
  9999, 45, 1, 1, 0.6

[heater_fan test_nozzle_fan]
pin: PA1
heater: extruder
"""
CONFIGS = {
    'printer.cfg': POWER_CONFIG,
    'printer_v2.cfg': POWER_CONFIG.replace(b'!PC9', b'!PD11'),
}
SAVED_CONFIG = (b'#*# <---------------------- SAVE_CONFIG ---------------------->\n'
                b'#*# [extruder]\n#*# pressure_advance = 0.035\n')


def load_heater_module(source):
    module = ModuleType('extras.heater_fan_test')
    exec(compile(source, 'heater_fan.py', 'exec'), vars(module))
    return module


NATIVE_FAN = load_heater_module(STOCK_MODULE)
PROFILE_FAN = load_heater_module(PATCHED_MODULE)


class Command:
    error = ValueError

    def __init__(self, **params):
        self.params = params

    def get(self, key, default=None):
        return self.params.get(key, default)

    def get_command_parameters(self):
        return self.params

    def get_raw_command_parameters(self):
        return ''

    def respond_info(self, message):
        self.reply = message


class GCode:
    error = ValueError

    def __init__(self):
        self.commands = {}

    def register_command(self, name, callback, **kwargs):
        if name in self.commands:
            raise ValueError(f'Duplicate command {name}')
        self.commands[name] = callback

    def register_mux_command(self, *args, **kwargs):
        pass

    def run_script_from_command(self, script):
        name, *pairs = shlex.split(script)
        return self.commands[name](Command(**dict(pair.split('=', 1) for pair in pairs)))


class Pin:
    def __init__(self):
        self.pwm = []

    def setup_max_duration(self, value):
        pass

    def setup_cycle_time(self, duration, hardware_pwm):
        pass

    def setup_start_value(self, start, shutdown):
        pass

    def get_mcu(self):
        return SimpleNamespace(estimated_print_time=lambda current: current)

    def set_pwm(self, print_time, value, min_time):
        self.pwm.append((print_time, value))


class Printer:
    def __init__(self, config_file):
        self.config_file = config_file
        self.targets = [0.0] * 4
        self.current = 25.0
        self.names = ['extruder', 'extruder1', 'extruder2', 'extruder3']
        self.events = defaultdict(list)
        self.objects = {
            'gcode': GCode(),
            'pins': SimpleNamespace(setup_pin=lambda kind, name: Pin()),
            'heaters': SimpleNamespace(lookup_heater=self.lookup_heater),
        }
        self.reactor = SimpleNamespace(monotonic=lambda: 0.0,
                                       register_timer=lambda cb, time: cb)

    def get_start_args(self):
        return {'config_file': str(self.config_file)}

    def load_object(self, config, name):
        if name == 'gcode_macro' and name not in self.objects:
            self.objects[name] = gcode_macro.load_config(config)
        return self.objects[name]

    def lookup_object(self, name, default=None):
        return self.objects.get(name, default)

    def lookup_heater(self, name):
        index = self.names.index(name)
        return SimpleNamespace(get_temp=lambda eventtime: (self.current, self.targets[index]))

    def get_reactor(self):
        return self.reactor

    def register_event_handler(self, event, callback):
        self.events[event].append(callback)


@unittest.skipIf(gcode_macro is None, 'Jinja2 is required to exercise the Klipper macros')
class ProfileTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.state = self.root / 'mode'

    def boot(self, filename='printer.cfg', installed=True, fan_name='power_fan'):
        path = self.root / ('mod' if installed else 'stock') / filename
        path.parent.mkdir(exist_ok=True)
        data = CONFIGS[filename]
        if installed:
            data = deploy.edit_config(data, True)
            data = data.replace(str(deploy.STATE).encode(), str(self.state).encode())
        path.write_bytes(data)
        printer = Printer(path)
        config = PrinterConfig(printer).read_main_config()
        if installed:
            printer.objects['u1_psu_fan'] = u1_psu_fan.load_config(config.getsection('u1_psu_fan'))
            for name in ('PSU_FAN_QUIET', 'PSU_FAN_STOCK'):
                section = config.getsection('gcode_macro ' + name)
                gcode_macro.load_config_prefix(section)
        module = PROFILE_FAN if installed else NATIVE_FAN
        fan = module.load_config_prefix(config.getsection('heater_fan ' + fan_name))
        for callback in printer.events['klippy:ready']:
            callback()
        return printer, fan

    def tick(self, printer, fan, targets):
        printer.targets = targets
        fan.callback(0.)
        return fan.get_status(0.)['speed']

    def test_real_macros_switch_and_survive_fresh_host_load(self):
        printer, fan = self.boot()
        self.assertEqual(self.tick(printer, fan, [270, 210, 45, 0]), 1.0)
        printer.objects['gcode'].run_script_from_command('PSU_FAN_QUIET')
        self.assertEqual(self.tick(printer, fan, [270, 210, 45, 0]), 0.4)
        self.assertEqual(self.state.read_bytes(), b'quiet\n')
        printer, fan = self.boot()
        self.assertEqual(self.tick(printer, fan, [220, 0, 0, 0]), 0.4)
        printer.objects['gcode'].run_script_from_command('PSU_FAN_STOCK')
        self.assertEqual(self.tick(printer, fan, [220, 0, 0, 0]), 0.6)
        self.assertEqual(self.state.read_bytes(), b'stock\n')
        printer, fan = self.boot()
        self.assertEqual(self.tick(printer, fan, [220, 0, 0, 0]), 0.6)
        self.assertEqual(printer.objects['u1_psu_fan'].get_status(0), {'mode': 'stock'})

    def test_rules_use_strict_target_thresholds_and_keep_native_stock_output(self):
        stock_printer, stock_fan = self.boot(installed=False)
        patched_printer, patched_fan = self.boot(filename='printer_v2.cfg')
        quiet_printer, quiet_fan = self.boot(filename='printer_v2.cfg')
        quiet_printer.objects['gcode'].run_script_from_command('PSU_FAN_QUIET')
        for targets in product((0, 1, 45, 45.01, 220, 260, 260.01, 280), repeat=4):
            self.assertEqual(self.tick(stock_printer, stock_fan, targets),
                             self.tick(patched_printer, patched_fan, targets))
            three = sorted(targets)[1] > 45
            want = 1.0 if three and max(targets) > 260 else (0.4 if max(targets) > 45 else 0.)
            self.assertEqual(self.tick(quiet_printer, quiet_fan, targets), want)
        quiet_printer.current = 275.0
        self.assertEqual(self.tick(quiet_printer, quiet_fan, [0] * 4), 0.)

    def test_quiet_preserves_native_kick_start(self):
        printer, fan = self.boot()
        printer.objects['gcode'].run_script_from_command('PSU_FAN_QUIET')
        self.assertEqual(self.tick(printer, fan, [220, 0, 0, 0]), 0.4)
        (start, kick), (finish, speed) = fan.fan.mcu_fan.pwm
        self.assertAlmostEqual(finish - start, 0.1)
        self.assertEqual((kick, speed), (1.0, 0.4))

    def test_quiet_only_controls_the_power_fan(self):
        printer, fan = self.boot(fan_name='test_nozzle_fan')
        printer.objects['gcode'].run_script_from_command('PSU_FAN_QUIET')
        self.assertEqual(self.tick(printer, fan, [220, 0, 0, 0]), 1.0)

    def test_storage_failure_does_not_enable_an_unsaved_mode(self):
        self.state.write_bytes(b'stock\n')
        printer, fan = self.boot()
        error = OSError('simulated device write failure')
        with patch.object(u1_psu_fan.os, 'replace', side_effect=error):
            with self.assertRaisesRegex(ValueError, 'Unable to persist'):
                printer.objects['gcode'].run_script_from_command('PSU_FAN_QUIET')
        self.assertEqual(self.state.read_bytes(), b'stock\n')
        self.assertFalse(list(self.root.glob('.mode-*')))
        self.assertEqual(self.tick(printer, fan, [220, 0, 0, 0]), 0.6)

    def test_invalid_configured_mode_falls_back_to_stock(self):
        self.state.write_bytes(b'invalid\n')
        with self.assertLogs(level='WARNING'):
            printer, fan = self.boot()
        self.assertEqual(self.tick(printer, fan, [220, 0, 0, 0]), 0.6)
        with self.assertRaisesRegex(ValueError, 'MODE must be'):
            printer.objects['gcode'].run_script_from_command('SET_PSU_FAN_MODE MODE=invalid')


class DeployTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.live = self.root / 'active'
        self.origin = self.root / 'origin'
        self.extras = self.root / 'extras'
        self.data = self.root / 'userdata'
        self.marker = self.root / '.debug'
        self.state = self.data / 'state/mode'
        self.service_script = self.root / 'S60klipper'
        self.service_script.touch(mode=0o755)
        self.full_version = self.root / 'FULLVERSION'
        self.full_version.write_text(build.BUILD + '\n')
        self.version = self.root / 'VERSION'
        self.version.write_text('2.2.0\n')
        self.lock = self.data / 'u1-purifier-override/deploy.lock'
        self.pid = 3000
        self.service_log = []
        self.job = 'standby'
        self.sd_active = False
        for directory in (self.live, self.origin, self.extras, self.data):
            directory.mkdir()
        self.heater = self.extras / 'heater_fan.py'
        self.plugin = self.extras / 'u1_psu_fan.py'
        self.heater.write_bytes(STOCK_MODULE)
        for location in (self.live, self.origin):
            for filename in deploy.PRINT_CONFIGS:
                (location / filename).write_bytes(CONFIGS[filename] + SAVED_CONFIG)
        self.config = self.live / 'printer.cfg'
        self.origin_config = self.origin / 'printer.cfg'
        self.fan_settings = {
            'temp_speed_table': [[9999, 260, 1, 3, 1], [9999, 45, 1, 1, 0.6]],
            'heater': ['extruder', 'extruder1', 'extruder2', 'extruder3'],
        }
        self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(patch.multiple(
            deploy, CONFIG_DIR=self.live, ORIGIN_CONFIG=self.origin, EXTRAS=self.extras,
            HEATER=self.heater, PLUGIN=self.plugin, DATA=self.data, STATE=self.state,
            BACKUP_DIR=self.data / 'backup', OVERLAY_FLAG=self.marker, LOCK=self.lock,
            FULL_VERSION=self.full_version, SERVICE=self.service_script, api=self.query,
            service=self.service, read_pid=lambda: self.pid,
        ))
        self.enterContext(patch.object(deploy.os, 'geteuid', return_value=0))
        self.enterContext(patch.object(deploy.pwd, 'getpwnam', return_value=SimpleNamespace(
            pw_uid=os.getuid(), pw_gid=os.getgid())))
        self.enterContext(patch.object(deploy.time, 'sleep'))

    def query(self, route):
        if route == '/server/info':
            return {'klippy_state': 'ready'}
        if route == deploy.BUSY_QUERY:
            return {'status': {'print_stats': {'state': self.job},
                               'virtual_sdcard': {'is_active': self.sd_active}}}
        if route == '/printer/info':
            return {'config_file': str(self.config), 'state': 'ready'}
        if route == '/printer/objects/query?configfile=settings':
            return {'status': {'configfile': {'settings': {'heater_fan power_fan': self.fan_settings}}}}
        if route == '/printer/gcode/help':
            names = ('PSU_FAN_QUIET', 'PSU_FAN_STOCK', 'SET_PSU_FAN_MODE')
            return dict.fromkeys(names) if deploy.BEGIN in self.config.read_bytes() else {}
        if route == '/printer/objects/query?u1_psu_fan=mode':
            return {'status': {'u1_psu_fan': {'mode': self.state.read_text().strip()}}}
        raise AssertionError(route)

    def service(self, action):
        self.service_log.append(action)
        if action == 'start':
            self.pid += 1

    def test_install_is_idempotent_and_rollback_preserves_other_config_changes(self):
        original_config = self.config.read_bytes()
        first = deploy.plan(True)
        deploy.prepare_install(first)
        self.assertTrue(self.marker.is_file())
        self.assertEqual(self.state.read_bytes(), b'quiet\n')
        for change in first:
            change.write(change.after)
        self.assertEqual(self.heater.read_bytes(), PATCHED_MODULE)
        self.assertIn(deploy.BEGIN, self.origin_config.read_bytes())
        self.assertEqual(self.config.read_bytes(), self.origin_config.read_bytes())
        self.state.write_bytes(b'stock\n')
        self.assertEqual(deploy.plan(True), [])
        deploy.prepare_install([])
        self.assertEqual(self.state.read_bytes(), b'stock\n')

        # Replicate the host SAVE_CONFIG whitespace normalization.
        prefix, marker, saved = self.config.read_bytes().partition(deploy.SAVE_CONFIG)
        saved_config = b'# user edit\n' + prefix.rstrip() + b'\n' + marker + saved
        self.config.write_bytes(saved_config)
        for change in deploy.plan(False):
            change.write(change.after)
        self.assertEqual(self.config.read_bytes(), b'# user edit\n' + original_config)
        self.assertEqual(self.heater.read_bytes(), STOCK_MODULE)
        self.assertFalse(self.plugin.exists())
        self.assertEqual(self.origin_config.read_bytes(), original_config)

    def test_failed_start_restores_module_and_both_configs(self):
        change_list = deploy.plan(True)
        originals = {change.path: change.before for change in change_list}
        startup_error = deploy.DeployError('simulated Klipper startup failure')
        with patch.object(deploy, 'wait_ready', side_effect=(startup_error, None)):
            with self.assertRaisesRegex(deploy.DeployError, '已恢复更改前的文件'):
                deploy.deploy(change_list, True)
        self.assertEqual({path: deploy.read_regular(path) for path in originals}, originals)

    def test_stock_hash_rejects_firmware_with_unknown_changes(self):
        self.heater.write_bytes(STOCK_MODULE + b'# unrelated changes\n')
        with self.assertRaisesRegex(deploy.DeployError, '不匹配'):
            deploy.plan(True)

    def test_install_repairs_traversal_after_a_restrictive_ssh_umask(self):
        self.data.chmod(0o700)
        old_umask = os.umask(0o077)
        try:
            deploy.prepare_install(deploy.plan(True))
        finally:
            os.umask(old_umask)
        self.assertEqual(stat.S_IMODE(self.data.stat().st_mode), 0o711)
        self.assertEqual(stat.S_IMODE(self.state.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(deploy.BACKUP_DIR.stat().st_mode), 0o700)

    def test_installer_never_stops_an_active_print(self):
        for job, sd_active in (('paused', False), ('standby', True)):
            with self.subTest(job=job, sd_active=sd_active):
                self.job = job
                self.sd_active = sd_active
                with self.assertRaisesRegex(deploy.DeployError, '打印任务'):
                    deploy.main('install')
        self.assertEqual(self.service_log, [])

    def test_installer_checks_build_and_stock_power_fan_settings(self):
        self.full_version.write_text('2.2.0.262_other-build\n')
        with self.assertRaisesRegex(deploy.DeployError, '仅支持'):
            deploy.main('install')
        self.full_version.write_text(build.BUILD + '\n')
        self.fan_settings['external_temp_sensor'] = 'soc'
        with self.assertRaisesRegex(deploy.DeployError, '额外调速设置'):
            deploy.main('install')
        self.assertEqual(self.service_log, [])

    def test_installers_coexist_and_roll_back_independently(self):
        for name, data in build.stock_modules().items():
            (self.extras / name).write_bytes(data)
        with patch.multiple(
            combined, EXTRAS=self.extras, SERVICE=self.service_script,
            VERSION=self.version, FULL_VERSION=self.full_version, BACKUP_DIR=self.lock.parent,
            OVERLAY_FLAG=self.marker, api=self.query, service=self.service,
            read_pid=lambda: self.pid,
        ):
            combined.run('install')
            other_fans = {self.extras / name: data for name, data in combined.payloads(
                'patched', build.STOCK_SHA256).items()}
            deploy.main('install')
            deploy.main('check')
            self.assertEqual(self.heater.read_bytes(), PATCHED_MODULE)
            self.assertEqual(self.plugin.read_bytes(), deploy.PLUGIN_SOURCE)
            deploy.main('rollback')
            self.assertEqual(self.heater.read_bytes(), STOCK_MODULE)
            self.assertFalse(self.plugin.exists())
            self.assertEqual({path: path.read_bytes() for path in other_fans}, other_fans)

            self.state.write_bytes(b'stock\n')
            deploy.main('install')
            combined.run('rollback-all')
            combined.run('install')
            deploy.main('check')
            self.assertEqual(self.heater.read_bytes(), PATCHED_MODULE)
            self.assertIn(deploy.BEGIN, self.config.read_bytes())
            self.assertEqual(self.state.read_bytes(), b'stock\n')


if __name__ == '__main__':
    unittest.main(verbosity=2)
