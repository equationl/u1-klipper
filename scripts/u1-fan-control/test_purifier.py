import copy
import importlib.util
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

REPOSITORY = Path(__file__).resolve().parents[2]
KLIPPER = Path(os.environ.get('U1_KLIPPER_REPO', REPOSITORY)).expanduser().resolve()
sys.path[:0] = [str(KLIPPER), str(KLIPPER / 'klippy')]
from extras import print_stats, purifier
from gcode import GCodeCommand

baseline = os.getenv('PURIFIER_BASELINE')
if baseline:
    spec = importlib.util.spec_from_file_location('extras.purifier_before', baseline)
    purifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(purifier)


class Reactor:
    NOW = 0.
    NEVER = float('inf')

    def __init__(self):
        self.now = 10.
        self.timers = {}

    def monotonic(self):
        return self.now

    def register_timer(self, fn):
        self.timers[fn] = self.NEVER
        return fn

    def update_timer(self, fn, when):
        self.timers[fn] = when

    def register_async_callback(self, fn):
        fn(self.now)


class Pin:
    def __init__(self):
        self.writes = []

    def setup_max_duration(self, _):
        pass

    def setup_cycle_time(self, *_):
        pass

    def setup_start_value(self, *_):
        pass

    def get_mcu(self):
        return self

    def estimated_print_time(self, timestamp):
        return timestamp

    def set_pwm(self, timestamp, value):
        self.writes.append((timestamp, value))

    def set_digital(self, timestamp, value):
        self.writes.append((timestamp, value))


class WebRequest:
    def __init__(self, kwargs):
        self.args = kwargs
        self.replies = []

    def get(self, key, default=None):
        return self.args.get(key, default)

    def get_int(self, key, default=None):
        return int(self.args[key]) if key in self.args else default

    def get_raw_parameters(self):
        return self.args

    def send(self, data):
        self.replies.append(data)


class Printer:
    def __init__(self, **options):
        self.options = {
            'exhaust_pin': 'exhaust', 'inner_pin': 'inner',
            'power_enable_pin': 'power', 'external_temp_sensor': 'cavity',
            'exhaust_kick_start_time': 0., 'inner_kick_start_time': 0.,
            'avg_temp_samples': 1,
        } | options
        self.commands = {}
        self.endpoints = {}
        self.events = {}
        self.reactor = Reactor()
        self.pins = {}
        self.alarms = []
        self.scripts = []
        self.saved = {}
        self.sd = SimpleNamespace(
            is_cmd_from_sd=lambda: self.from_print,
            get_pl_print_file_env=lambda: None,
            get_pl_print_layer_info=lambda: None,
            force_record_pl_print_file_env=lambda: None,
            work_timer=object(), pl_allow_save_env=True,
        )
        self.from_print = False
        self.temperature = 33.
        self.sensor = SimpleNamespace(get_temp=lambda _: (self.temperature, 0.))
        self.gcode_move = SimpleNamespace(get_status=lambda _: {
            'position': SimpleNamespace(e=0.), 'extrude_factor': 1.,
        })
        self.objects = {
            'pins': self, 'gcode': self, 'webhooks': self, 'virtual_sdcard': self.sd,
            'temperature_sensor cavity': self.sensor, 'gcode_move': self.gcode_move,
            'toolhead': SimpleNamespace(max_physical_extruder_num=4,
                                        max_logical_extruder_num=32),
        }
        self.stats = self.objects['print_stats'] = print_stats.PrintStats(self)
        self.purifier = purifier.Purifier(self)
        self.purifier._power_detected = True
        self.send_event('klippy:ready')

    def get_printer(self):
        return self

    def get_reactor(self):
        return self.reactor

    def get_snapmaker_config_dir(self, *_):
        return '/fake-config'

    def load_snapmaker_config_file(self, path, default, **_):
        return copy.deepcopy(self.saved.get(path, default))

    def update_snapmaker_config_file(self, path, data, default):
        self.saved[path] = copy.deepcopy(data)
        return True

    def get(self, name, default=None, **_):
        return self.options.get(name, default)

    getfloat = getint = getboolean = get

    def lookup_object(self, name, default=None):
        return self.objects.get(name, default)

    def load_object(self, _, name):
        return self.objects[name]

    def setup_pin(self, kind, name):
        return self.pins.setdefault(name, Pin())

    def register_event_handler(self, name, fn):
        self.events.setdefault(name, []).append(fn)

    def send_event(self, name, *args):
        for fn in self.events.get(name, ()):
            fn(*args)

    def register_command(self, name, fn, **_):
        self.commands[name] = fn

    def register_endpoint(self, name, fn):
        self.endpoints[name] = fn

    def raise_structured_code_exception(self, code, text):
        self.alarms.append(code)

    def send_status(self, name):
        pass

    def respond_info(self, message, **_):
        pass

    respond_raw = respond_info

    def run_script(self, script):
        self.scripts.append(script)
        if script == 'PAUSE':
            self.stats.note_pause()

    def command(self, command, from_print=False, **kwargs):
        params = {k: str(v) for k, v in kwargs.items()}
        line = command + ' ' + ' '.join(f'{k}={v}' for k, v in params.items())
        self.from_print = from_print
        try:
            self.commands[command](GCodeCommand(self, command, line, params, False))
        finally:
            self.from_print = False

    def web(self, fan='exhaust', **kwargs):
        request = WebRequest({'fan': fan, **kwargs})
        self.endpoints['control/purifier'](request)
        return request.replies[-1]

    def mode(self, mode=1, **kwargs):
        self.command('SET_PURIFIER_MODE', from_print=True, MODE=mode, **kwargs)

    def start(self):
        self.stats.set_current_file('test.gcode')
        self.stats.note_start()

    def sample(self, temp, elapsed=1.):
        self.reactor.now += elapsed
        self.temperature = temp
        self.purifier._periodic_status_check(self.reactor.now)

    def speed(self, fan='exhaust'):
        return self.purifier.get_status(self.reactor.now)[fan + '_fan']['speed']


class PurifierTests(unittest.TestCase):
    def cooling_job(self, **params):
        p = Printer()
        p.start()
        p.mode(**({'FAN_SPEED': .4, 'DESIRE_TEMP': 45, 'ALARM_TEMP': 51} | params))
        p.sample(33.)
        return p

    def test_automatic_regulation_without_manual_input(self):
        p = self.cooling_job()
        p.sample(47., 51.)
        self.assertGreater(p.speed(), .4)
        p.sample(51., 51.)
        self.assertEqual(p.speed(), 1.)

    def test_idle_changes_do_not_lock_next_job(self):
        p = Printer()
        p.web(speed=22)
        self.assertEqual(p.speed(), .22)
        p.start()
        p.mode(FAN_SPEED=.4, DESIRE_TEMP=45, ALARM_TEMP=51)
        self.assertEqual(p.speed(), .4)

    def test_web_override_survives_normal_thermal_adjustments(self):
        p = self.cooling_job()
        self.assertEqual(p.web(speed=20), {'state': 'success'})
        for temp in (44., 48., 50.9, 47., 38.):
            p.sample(temp, 51.)
            self.assertEqual(p.speed(), .2)

    def test_non_speed_web_update_does_not_lock_output(self):
        p = self.cooling_job()
        self.assertEqual(p.web(delay=30), {'state': 'success'})
        p.sample(49., 51.)
        self.assertGreater(p.speed(), .4)

    def test_repeated_print_commands_do_not_override_web_control(self):
        p = self.cooling_job()
        p.web(speed=20)
        p.command('SET_PURIFIER', from_print=True, FAN='exhaust', SPEED=.6)
        self.assertEqual(p.speed(), .2)
        p.mode(FAN_SPEED=.6, DESIRE_TEMP=45, ALARM_TEMP=51)
        self.assertEqual(p.speed(), .2)

    def test_console_override_survives_pause_and_resume(self):
        p = self.cooling_job()
        p.command('SET_PURIFIER', FAN='exhaust', SPEED=.27)
        p.stats.note_pause()
        p.sample(49., 51.)
        self.assertEqual(p.speed(), .27)
        p.web(speed=21)
        p.stats.note_start()
        p.sample(47., 1.)
        p.sample(50., 51.)
        self.assertEqual(p.speed(), .21)

    def test_file_set_command_alone_remains_automatic(self):
        p = self.cooling_job()
        p.command('SET_PURIFIER', from_print=True, FAN='exhaust', SPEED=.21)
        self.assertEqual(p.speed(), .21)
        p.sample(48., 51.)
        self.assertGreater(p.speed(), .4)

    def test_critical_protection_is_immediate_and_restores_latest_manual(self):
        for alarm, desired in ((48, 42), (51, 45)):
            with self.subTest(alarm=alarm):
                p = self.cooling_job(DESIRE_TEMP=desired, ALARM_TEMP=alarm)
                p.web(speed=20)
                p.sample(alarm - .1)
                self.assertEqual(p.speed(), .2)
                p.sample(alarm)
                self.assertEqual(p.speed(), 1.)
                previous_writes = list(p.pins['exhaust'].writes)
                p.web(speed=15)
                self.assertEqual(p.pins['exhaust'].writes, previous_writes)
                p.sample(alarm - .1)
                self.assertEqual(p.speed(), .15)

    def test_dynamic_disabled_retains_manual_critical_protection(self):
        p = self.cooling_job(DYNAMIC_FAN_CONTROL=0)
        p.sample(52., 51.)
        self.assertEqual(p.speed(), .4)
        p.web(speed=23)
        self.assertEqual(p.speed(), 1.)
        p.sample(50.)
        self.assertEqual(p.speed(), .23)

    def test_average_temperature_and_pwm_power_limit(self):
        p = Printer(avg_temp_samples=3, exhaust_max_power=.75)
        p.start()
        p.mode(FAN_SPEED=.4, DESIRE_TEMP=45, ALARM_TEMP=51)
        p.web(speed=20)
        for temp in (33., 33., 53.):
            p.sample(temp)
        self.assertAlmostEqual(p.speed(), .15)
        for _ in range(3):
            p.sample(51.)
        self.assertEqual(p.speed(), .75)
        p.sample(50.)
        self.assertAlmostEqual(p.speed(), .15)

    def test_sustained_overheat_alarms_despite_repeated_setup(self):
        p = self.cooling_job()
        p.web(speed=15)
        p.sample(51.5, 120.)
        p.mode(FAN_SPEED=.6, DESIRE_TEMP=45, ALARM_TEMP=51)
        p.sample(51.5, 119.)
        self.assertEqual(p.scripts, [])
        p.sample(51.5, 1.)
        self.assertEqual(p.scripts, ['PAUSE'])
        self.assertEqual(p.alarms, ['0002-0533-0000-0001'])
        self.assertEqual(p.stats.state, 'paused')
        p.sample(50.)
        self.assertEqual(p.speed(), .15)

    def test_changed_alarm_limit_applies_within_same_mode(self):
        p = self.cooling_job()
        p.web(speed=20)
        p.sample(49.)
        p.mode(FAN_SPEED=.5, DESIRE_TEMP=42, ALARM_TEMP=48)
        p.sample(49.)
        self.assertEqual(p.speed(), 1.)
        p.sample(47.)
        self.assertEqual(p.speed(), .2)

    def test_delayed_manual_off_and_overheat_cancel_pending_timer(self):
        p = self.cooling_job()
        p.web(speed=0, delay=30, skip_delay=0)
        delay_timer = p.purifier._exhaust_delay_timer
        self.assertEqual(p.reactor.timers[delay_timer], p.reactor.now + 30)
        p.sample(35.)
        self.assertEqual(p.speed(), .4)
        p.sample(51.)
        self.assertEqual(p.speed(), 1.)
        self.assertEqual(p.reactor.timers[delay_timer], p.reactor.NEVER)
        p.sample(49.)
        self.assertEqual(p.speed(), 0.)

    def test_inner_control_survives_reapplying_internal_circulation(self):
        p = Printer()
        p.start()
        p.mode(2, FAN_SPEED=.6, DESIRE_TEMP=40)
        p.web(fan='inner', speed=30)
        p.command('SET_PURIFIER', from_print=True, FAN='inner', SPEED=.6)
        p.mode(3, FAN_SPEED=.6, DESIRE_TEMP=45)
        p.sample(46.)
        self.assertEqual(p.speed('inner'), .3)
        self.assertEqual(p.speed(), 0.)

    def test_cooling_mode_keeps_manual_inner_speed(self):
        for desired, alarm in ((42, 48), (45, 51)):
            with self.subTest(alarm=alarm):
                settings = {'DESIRE_TEMP': desired, 'ALARM_TEMP': alarm,
                            'FAN_SPEED': .6}
                p = self.cooling_job(**settings)
                self.assertEqual(p.web(fan='inner', speed=30),
                                 {'state': 'success'})
                p.web(speed=25)
                p.mode(**settings)
                p.command('SET_PURIFIER', from_print=True, FAN='inner',
                          SPEED=.6)
                p.stats.note_pause()
                p.sample(alarm)
                self.assertEqual(p.speed('inner'), .3)
                self.assertEqual(p.speed(), 1.)
                p.stats.note_start()
                p.sample(alarm - .1)
                self.assertEqual(p.speed('inner'), .3)
                self.assertEqual(p.speed(), .25)

    def test_manual_inner_speed_survives_active_mode_changes(self):
        p = Printer()
        p.start()
        p.mode(3, FAN_SPEED=.6)
        p.command('SET_PURIFIER', FAN='inner', SPEED=.32)
        for mode in (1, 2, 3, 1):
            with self.subTest(mode=mode):
                p.mode(mode, FAN_SPEED=.6)
                p.sample(35.)
                self.assertEqual(p.speed('inner'), .32)
        p.mode(0)
        self.assertEqual(p.speed('inner'), 0.)
        p.stats.note_complete()
        p.start()
        p.mode(1, FAN_SPEED=.6)
        self.assertEqual(p.speed('inner'), 0.)
        p.mode(3, FAN_SPEED=.6)
        self.assertEqual(p.speed('inner'), .6)

    def test_inner_delayed_manual_off_survives_mode_updates(self):
        p = Printer()
        p.start()
        p.web(fan='inner', speed=30)
        p.web(fan='inner', speed=0, delay=30, skip_delay=0)
        delay_timer = p.purifier._inner_delay_timer
        deadline = p.reactor.now + 30.
        for mode in (1, 1, 2, 3):
            p.mode(mode, FAN_SPEED=.6)
            self.assertEqual(p.reactor.timers[delay_timer], deadline)
            self.assertEqual(p.speed('inner'), .3)
        p.reactor.now = deadline
        delay_timer(deadline)
        p.mode(3, FAN_SPEED=.6)
        self.assertEqual(p.speed('inner'), 0.)

    def test_inner_fan_fault_is_still_reported(self):
        p = Printer(fan_rpm_fault_threshold=1)
        p.purifier._inner_fan.tachometer = SimpleNamespace(get_status=lambda _: {'rpm': 0})
        p.start()
        p.mode(3, FAN_SPEED=.6)
        p.web(fan='inner', speed=30)
        p.sample(45.)
        p.sample(45.)
        self.assertEqual(p.scripts, ['PAUSE'])
        self.assertEqual(p.alarms, ['0002-0533-0000-0000'])

    def test_end_cancel_and_error_release_override(self):
        for finish in ('complete', 'cancel', 'error'):
            with self.subTest(finish=finish):
                p = self.cooling_job(DELAY_OFF=0)
                p.web(speed=20)
                p.mode(0)
                self.assertEqual(p.speed(), 0.)
                if finish == 'complete':
                    p.stats.note_complete()
                elif finish == 'cancel':
                    p.stats.note_pause()
                    p.send_event('pause_resume:cancel')
                    p.stats.note_cancel()
                else:
                    p.stats.note_error('failed')
                p.start()
                p.mode(FAN_SPEED=.5, DESIRE_TEMP=42, ALARM_TEMP=48)
                p.sample(35.)
                self.assertEqual(p.speed(), .5)

    def test_no_cover_rejects_speed_command(self):
        p = self.cooling_job()
        p.purifier._power_detected = False
        self.assertEqual(p.web(speed=20)['state'], 'error')

    def test_debounce_resets_between_opposite_transitions(self):
        cover = Printer().purifier
        cover._power_detected = False
        readings = (0.1, 0.98, 0.1)
        states = (True, False, True)
        for reading, detected in zip(readings, states):
            with self.subTest(detected=detected):
                for report in range(cover.power_det_debounce_threshold):
                    cover._adc_callback(report, reading)
                self.assertEqual(cover._power_detected, detected)
                self.assertEqual(cover.power_det_debounce_count, 0)


if __name__ == '__main__':
    unittest.main(verbosity=2)
