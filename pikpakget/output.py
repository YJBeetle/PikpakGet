"""Terminal output and per-series logs."""
import os
import sys
import threading
import time
import unicodedata

LOG_PROGRESS_INTERVAL = 300


def human(nbytes):
    """Binary units, labelled as such.

    PikPak's own quota is 6442450944 bytes, i.e. exactly 6 GiB, so reporting the
    same number as "6 GB" understates it by 7% and makes two tools' figures refuse
    to reconcile."""
    value, unit = float(nbytes), 'B'
    for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB'):
        if abs(value) < 1024 or unit == 'PiB':
            return f'{value:.1f}{unit}'
        value /= 1024


class Log:
    def __init__(self, path=None, quiet=False, verbose=False):
        self.quiet = quiet
        self.verbose = verbose
        self.handle = None
        self.is_terminal = sys.stdout.isatty()
        self._transfer_visible = False
        self._last_sparse = 0.0
        self._output_lock = threading.RLock()
        if path:
            os.makedirs(os.path.dirname(path) or '.', mode=0o700, exist_ok=True)
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            os.fchmod(descriptor, 0o600)
            self.handle = os.fdopen(descriptor, 'a', encoding='utf-8')

    def close(self):
        # idempotent: main closes the log it opened on every exit path, while a
        # library caller keeps writing to the one it built itself
        handle, self.handle = self.handle, None
        if handle:
            handle.close()

    def __call__(self, message, level='info'):
        with self._output_lock:
            self.clear_transfer()
            self._write(message, level)

    def clear_transfer(self):
        with self._output_lock:
            if self._transfer_visible:
                print('\r\033[2K', end='', flush=True)
                self._transfer_visible = False

    def transfer(self, message):
        if self.quiet:
            return
        with self._output_lock:
            if self.is_terminal:
                # Keep the line within the terminal width, avoiding wrapped remnants.
                try:
                    width = os.get_terminal_size(sys.stdout.fileno()).columns
                except (OSError, ValueError):
                    width = 100
                visible, used = [], 0
                for char in message:
                    used += 2 if unicodedata.east_asian_width(char) in ('W', 'F') else 1
                    if used >= width:
                        break
                    visible.append(char)
                print('\r\033[2K' + ''.join(visible), end='', flush=True)
                self._transfer_visible = True
                now = time.monotonic()
                if now - self._last_sparse >= LOG_PROGRESS_INTERVAL:
                    self._last_sparse = now
                    self._file_line(message)
            else:
                self._write(message)

    def _file_line(self, message, level='info'):
        if self.handle:
            self.handle.write(f'{time.strftime("%Y-%m-%d %H:%M:%S")} '
                              f'{level.upper()[:4]} {message}\n')
            self.handle.flush()

    def _write(self, message, level='info'):
        stamp = time.strftime('%H:%M:%S')
        if level == 'debug' and not self.verbose:
            return
        # --quiet still surfaces warnings, otherwise a stalled run looks healthy
        if not (self.quiet and level not in ('warn', 'error')):
            print(f'{stamp} {level.upper()[:4]} {message}', flush=True)
        self._file_line(message, level)
