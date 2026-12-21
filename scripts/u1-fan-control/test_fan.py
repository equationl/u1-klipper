"""Exercise the U1 fan command paths and PWM output without a printer."""

from collections import defaultdict
import os
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest


root = Path(__file__).resolve().parents[2]
extras = ModuleType('u1_test_extras')
original = root / 'klippy/extras'
extras.__path__ = [str(Path(os.environ.get('U1_FAN_BUNDLE', root)) / 'klippy/extras'),
                   str(original)]
sys.modules[extras.__name__] = extras
sys.modules[f'{extras.__name__}.pulse_counter'] = ModuleType('pulse_counter')
from u1_test_extras import fan, fan_generic


class Pin:
    def __init__(self):
        self.output = []

    def setup_max_duration(self, duration):
        pass

    def setup_cycle_time(self, duration, hardware):
        pass

    def setup_start_value(self, start, shutdown):
        self.shutdown = shutdown

    def get_mcu(self):
        return self

    def estimated_print_time(self, system_time):
        return system_time

    def set_pwm(self, print_time, value, min_time):
        self.output.append((print_time, value))


class Printer:
    def __init__(self):
        self.events = defaultdict(list)
        self.sd = SimpleNamespace(from_file=False, must_pause_work=False)
        self.sd.is_cmd_from_sd = lambda: self.sd.from_file
        self.pause = SimpleNamespace(is_paused=False)
        self.percentage_rpc = {}
        self.commands = {}
        self.generic_commands = {}
        self.objects = {
            'gcode': SimpleNamespace(
                register_command=self.commands.__setitem__,
                register_mux_command=lambda _, key, name, fn, desc:
                self.generic_commands.__setitem__(name, fn),
            ),
            'webhooks': SimpleNamespace(
                register_endpoint=lambda endpoint, fn: None,
                register_mux_endpoint=lambda endpoint, key, name, fn:
                self.percentage_rpc.__setitem__(name, fn),
            ),
            'pins': SimpleNamespace(setup_pin=lambda _, pin: Pin()),
            'virtual_sdcard': self.sd,
            'pause_resume': self.pause,
        }

    def get_reactor(self):
        return SimpleNamespace(monotonic=lambda: 1.)

    def lookup_object(self, name, default=None):
        return self.objects.get(name, default)

    def register_event_handler(self, event, handler):
        self.events[event].append(handler)

    def send_event(self, event, *args):
        for handler in self.events[event]:
            handler(*args)


class Config:
    def __init__(self, printer, name, **kwargs):
        self.printer, self.name = printer, name
        if name == 'fan':
            printer.main_fan_config = self
        self.options = {'pin': name, **kwargs}

    def get_printer(self):
        return self.printer

    def get_name(self):
        return self.name

    def get(self, key, default=None, **kwargs):
        return self.options.get(key, default)

    getfloat = getint = getboolean = get

    def has_section(self, name):
        return name == 'fan'

    def getsection(self, name):
        return self.printer.main_fan_config


class Command:
    def __init__(self, **params):
        self.params = params

    def get_float(self, key, default=None, **kwargs):
        return float(self.params[key]) if key in self.params else default

    def get_int(self, key, default=None, **kwargs):
        return int(self.params[key]) if key in self.params else default


class FanTests(unittest.TestCase):
    def setUp(self):
        self.printer = Printer()
        self.main = fan.load_config(Config(
            self.printer, 'fan', aux_cool_fan='cavity_fan', aux_cool_fan_id=2,
            exhaust_fan='other', exhaust_fan_id=3,
        ))
        self.aux = self.load_fan('cavity_fan')
        self.other = self.load_fan('other')

    def load_fan(self, name, **options):
        section = f'fan_generic {name}'
        obj = fan_generic.load_config_prefix(Config(self.printer, section, **options))
        self.printer.objects[section] = obj
        return obj.fan

    def event(self, name):
        self.printer.send_event(name)

    def start(self):
        self.event('print_stats:new_task_start')
        self.event('print_stats:start')

    def set_aux(self, speed):
        self.printer.commands['M106'](Command(P=2, S=speed))

    def off_aux(self):
        self.printer.commands['M107'](Command(P=2))

    def set_generic(self, speed, **kwargs):
        self.printer.generic_commands['cavity_fan'](Command(SPEED=speed, **kwargs))

    def manual(self, percent):
        request = Command(S=percent)
        replies = []
        request.send = replies.append
        self.printer.percentage_rpc['cavity_fan'](request)
        self.assertEqual(replies, [{'state': 'success'}])

    def speeds(self, fan=None):
        output = (fan if fan is not None else self.aux).mcu_fan.output
        return [speed for _, speed in output]

    def test_pla_commands_cap_first_layer_and_tool_switch(self):
        self.start()
        self.set_aux(0)
        self.set_aux(178)
        self.set_aux(255)
        self.set_aux(0)
        self.set_aux(178)
        self.assertEqual(self.speeds(), [1., .5, 0., 1., .5])

    def test_automatic_low_speed_keeps_the_stock_kick_start(self):
        self.set_aux(51)
        self.assertEqual(self.speeds(), [1., .2])
        start, target = self.aux.mcu_fan.output
        self.assertAlmostEqual(target[0] - start[0], .1)

    def test_generic_macros_and_speed_restore_share_the_cap(self):
        self.set_generic(1.)
        self.assertEqual(self.aux.last_fan_value, .5)
        self.set_generic(0.)
        self.main.resume_all_fan_speed({'extendable_fan': {2: .75}})
        self.assertEqual(self.speeds(), [1., .5, 0., 1., .5])

    def test_no_change_to_main_or_other_fan_kick_start(self):
        self.printer.commands['M106'](Command(S=178))
        self.printer.commands['M106'](Command(P=3, S=178))
        for obj in (self.main.fan, self.other):
            self.assertEqual(self.speeds(obj), [1., 178 / 255])

    def test_manual_above_cap_beats_commands_and_restore(self):
        self.start()
        saved = self.main.get_all_fan_speed()
        self.manual(75)
        self.set_aux(255)
        self.set_aux(0)
        self.off_aux()
        self.set_generic(.3)
        self.main.resume_all_fan_speed(saved)
        self.assertEqual(self.speeds(), [1., .75])

    def test_manual_zero_is_sticky(self):
        self.start()
        self.set_aux(178)
        self.manual(0)
        self.set_aux(255)
        self.assertEqual(self.speeds(), [1., .5, 0.])

    def test_manual_low_speed_keeps_the_stock_kick_start(self):
        self.start()
        self.manual(30)
        self.set_aux(200)
        self.assertEqual(self.speeds(), [1., .3])

    def test_idle_manual_value_does_not_carry_into_print(self):
        self.manual(100)
        self.start()
        self.assertEqual(self.speeds(), [1., .5])
        self.off_aux()
        self.assertEqual(self.aux.last_fan_value, 0.)

    def test_paused_manual_update_applies_on_resume_only(self):
        self.start()
        self.manual(75)
        saved = self.main.get_all_fan_speed()
        self.event('print_stats:paused')
        self.manual(85)
        self.main.resume_all_fan_speed(saved)
        self.assertEqual(self.speeds(), [1., .75, 0.])
        self.event('print_stats:start')
        self.assertEqual(self.speeds(), [1., .75, 0., 1., .85])
        self.set_generic(.1)
        self.assertEqual(self.aux.last_fan_value, .85)

    def test_file_pause_captures_speed_before_m107(self):
        self.start()
        self.set_aux(178)
        self.printer.sd.must_pause_work = True
        self.printer.pause.is_paused = True
        self.off_aux()
        self.event('print_stats:paused')
        self.printer.sd.must_pause_work = False
        self.printer.pause.is_paused = False
        self.event('print_stats:start')
        self.assertEqual(self.speeds(), [1., .5, 0., 1., .5])

    def test_repeated_pause_keeps_original_auto_speed(self):
        self.start()
        self.set_generic(.25)
        self.event('print_stats:paused')
        self.off_aux()
        self.event('print_stats:paused')
        self.main.resume_all_fan_speed({'extendable_fan': {2: 0.}})
        self.event('print_stats:start')
        self.assertEqual(self.speeds(), [1., .25, 0., 1., .25])

    def test_stop_clears_selection_and_file_reset_turns_fan_off(self):
        self.start()
        self.manual(90)
        self.event('print_stats:stop')
        self.start()
        self.set_aux(178)
        self.event('virtual_sdcard:reset_file')
        self.assertEqual(self.speeds(), [1., .9, 0., 1., .5, 0.])

    def test_restart_stop_bypasses_manual_priority(self):
        self.start()
        self.manual(75)
        self.printer.send_event('gcode:request_restart', 2.)
        self.assertEqual(self.speeds(), [1., .75, 0.])

    def test_saved_power_loss_gcode_starts_in_automatic_mode(self):
        self.set_aux(224)
        self.start()
        self.assertEqual(self.aux.last_fan_value, .5)
        self.off_aux()
        self.assertEqual(self.aux.last_fan_value, 0.)

    def test_explicit_console_manual_but_file_gcode_is_automatic(self):
        self.start()
        self.printer.sd.from_file = True
        self.set_generic(.9, MANUAL=1)
        self.assertEqual(self.aux.last_fan_value, .5)
        self.printer.sd.from_file = False
        self.set_generic(.9, MANUAL=1)
        self.set_aux(0)
        self.assertEqual(self.aux.last_fan_value, .9)

    def test_nonfinite_automatic_input_stays_at_or_below_cap(self):
        self.set_aux(float('nan'))
        self.set_generic(float('inf'))
        self.assertEqual(self.speeds(), [1., .5])

    def test_smaller_hardware_maximum_is_preserved(self):
        self.aux = self.load_fan('cavity_fan', max_power=.4)
        self.set_aux(178)
        self.assertEqual(self.speeds(), [.4, 178 / 255 * .4])
        self.manual(100)
        self.assertEqual(self.aux.last_fan_value, .4)


if __name__ == '__main__':
    unittest.main()
