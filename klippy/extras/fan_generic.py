# Support fans that are controlled by gcode
#
# Copyright (C) 2016-2020  Kevin O'Connor <kevin@koconnor.net>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
from . import fan
import logging

class AuxiliaryCoolingFan(fan.Fan):
    AUTO_MAX_POWER = 0.5

    def __init__(self, config, default_shutdown_speed=0.):
        super().__init__(config, default_shutdown_speed)
        self._print_active = False
        self._manual_speed = None
        self._pause_speed = None
        handlers = (
            ('print_stats:new_task_start', self._start_print),
            ('print_stats:paused', self._pause_print),
            ('print_stats:start', self._resume_print),
            ('print_stats:stop', self._stop_print),
            ('virtual_sdcard:reset_file', self._stop_print),
        )
        for event, handler in handlers:
            self.printer.register_event_handler(event, handler)

    def _limit_automatic_speed(self, value):
        return min(self.AUTO_MAX_POWER / self.max_power, value)

    def set_speed_from_command(self, value, control_enable=True):
        if not self._is_paused() and self._manual_speed is None:
            limit = self._limit_automatic_speed(value)
            super().set_speed_from_command(limit, control_enable)

    def set_manual_speed(self, value):
        value = min(1., max(0., value))
        if not self._is_paused():
            super().set_speed_from_command(value)
        if self._print_active:
            self._manual_speed = value

    def _is_paused(self):
        # PAUSE_BASE can run before the virtual SD worker reports the pause.
        if self._print_active and self._pause_speed is None:
            pause_resume = self.printer.lookup_object('pause_resume', None)
            if pause_resume is not None and pause_resume.is_paused:
                virtual_sdcard = self.printer.lookup_object('virtual_sdcard', None)
                if virtual_sdcard is None or virtual_sdcard.must_pause_work:
                    self._pause_print()
        return self._pause_speed is not None

    def _start_print(self):
        self._print_active = True
        self._manual_speed = self._pause_speed = None
        if self.last_fan_value > self.AUTO_MAX_POWER:
            super().set_speed_from_command(self._limit_automatic_speed(1.))

    def _pause_print(self):
        if self._print_active and self._pause_speed is None:
            self._pause_speed = self.last_fan_value / self.max_power
            super().set_speed_from_command(0.)

    def _resume_print(self):
        if self._pause_speed is not None:
            speed = self._pause_speed
            if self._manual_speed is not None:
                speed = self._manual_speed
            self._pause_speed = None
            super().set_speed_from_command(speed)

    def _stop_print(self):
        if self._print_active:
            self._print_active = False
            self._manual_speed = self._pause_speed = None
            super().set_speed_from_command(0.)

class PrinterFanGeneric:
    cmd_SET_FAN_SPEED_help = "Sets the speed of a fan"
    def __init__(self, config):
        self.printer = config.get_printer()
        self.fan_name = config.get_name().split()[-1]
        self.is_auxiliary = (config.has_section('fan')
                             and config.getsection('fan').get(
                                 'aux_cool_fan', None) == self.fan_name)
        fan_class = AuxiliaryCoolingFan if self.is_auxiliary else fan.Fan
        self.fan = fan_class(config, default_shutdown_speed=0.)

        gcode = self.printer.lookup_object("gcode")
        gcode.register_mux_command("SET_FAN_SPEED", "FAN",
                                   self.fan_name,
                                   self.cmd_SET_FAN_SPEED,
                                   desc=self.cmd_SET_FAN_SPEED_help)
        wh = self.printer.lookup_object('webhooks')
        wh.register_mux_endpoint("control/generic_fan", 'fan', self.fan_name, self._handle_control_generic_fan)
    def _handle_control_generic_fan(self, web_request):
        try:
            speed = web_request.get_int('S', 0)
            if speed > 100:
                speed = 100
            if speed < 0:
                speed = 0
            if self.is_auxiliary:
                self.fan.set_manual_speed(speed / 100.0)
            else:
                self.fan.set_speed_from_command(speed / 100.0)
            web_request.send({'state': 'success'})
        except Exception as e:
            logging.error(f'failed to set fan: {str(e)}')
            web_request.send({'state': 'error', 'message': str(e)})
    def get_status(self, eventtime):
        return self.fan.get_status(eventtime)
    def cmd_SET_FAN_SPEED(self, gcmd):
        speed = gcmd.get_float('SPEED', 0.)
        if self.is_auxiliary and gcmd.get_int('MANUAL', 0, minval=0, maxval=1):
            virtual_sdcard = self.printer.lookup_object('virtual_sdcard', None)
            if virtual_sdcard is None or not virtual_sdcard.is_cmd_from_sd():
                self.fan.set_manual_speed(speed)
                return
        self.fan.set_speed_from_command(speed)

def load_config_prefix(config):
    return PrinterFanGeneric(config)
