# Persist the Snapmaker U1 power-supply fan profile.
# This file may be distributed under the terms of the GNU GPLv3 license.
import logging
import os
from pathlib import Path
import tempfile


MODES = ('stock', 'quiet')


class PrinterPSUFan:
    def __init__(self, config):
        self.state_file = Path(config.get('state_file'))
        self.mode = self._read_mode()
        gcode = config.get_printer().lookup_object('gcode')
        gcode.register_command('SET_PSU_FAN_MODE', self.cmd_SET_PSU_FAN_MODE,
                               desc='Set or report the saved PSU fan mode')

    def _read_mode(self):
        try:
            mode = self.state_file.read_text(encoding='ascii').strip()
        except FileNotFoundError:
            return None
        except (OSError, UnicodeError):
            logging.exception('Unable to read the U1 PSU fan mode')
            return None
        if mode not in MODES:
            logging.warning('Invalid U1 PSU fan mode, using stock behavior')
            return None
        return mode

    def _save_mode(self, mode):
        parent_fd = os.open(self.state_file.parent, os.O_RDONLY | os.O_DIRECTORY)
        pending = None
        try:
            with tempfile.NamedTemporaryFile(
                    mode='w', encoding='ascii', dir=self.state_file.parent,
                    prefix='.mode-', delete=False) as stream:
                pending = Path(stream.name)
                stream.write(mode + '\n')
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(pending, self.state_file)
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)
            if pending is not None:
                pending.unlink(missing_ok=True)

    def cmd_SET_PSU_FAN_MODE(self, gcmd):
        mode = gcmd.get('MODE', '').strip().lower()
        if not mode:
            gcmd.respond_info('PSU fan is using %s mode.' % (self.mode or 'stock'))
            return
        if mode not in MODES:
            raise gcmd.error('MODE must be QUIET or STOCK')
        if mode != self.mode:
            try:
                self._save_mode(mode)
            except OSError as error:
                # If the rename succeeded but directory sync failed, reflect
                # the file we can read while reporting the durability error.
                self.mode = self._read_mode()
                raise gcmd.error('Unable to persist the PSU fan mode: %s' % error)
            self.mode = mode
        gcmd.respond_info('PSU fan %s mode is saved.' % mode)

    def get_status(self, eventtime):
        return {'mode': self.mode or 'stock'}

    def select_speed(self, eventtime, heaters, stock_speed):
        if self.mode != 'quiet':
            return stock_speed
        targets = [heater.get_temp(eventtime)[1] for heater in heaters]
        heating_count = sum(target > 45.0 for target in targets)
        if heating_count >= 3 and any(target > 260.0 for target in targets):
            return 1.0
        return 0.4 if heating_count else 0.0


def load_config(config):
    return PrinterPSUFan(config)
