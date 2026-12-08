"""Terminal composer for interactive Runtime sessions."""

import codecs
import os
import select
import sys
import termios
import tty
from contextlib import contextmanager
from time import sleep


_ESCAPE_KEYS = {b'\x1b[200~': 'paste_start', b'\x1b[201~': 'paste_end', b'\x1b[A': 'up',
                b'\x1b[B': 'down', b'\x1b[C': 'right', b'\x1b[D': 'left',
                b'\x1b\n': 'newline', b'\x1b\r': 'newline'}
_PASTE_ESCAPE_KEYS = {b'\x1b[201~': 'paste_end'}


class Composer:
    def __init__(self):
        self.history = []
        self.waiting = b''
        self.decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
        self.text = ''
        self.cursor = 0
        self.pasting = False
        self.index = 0
        self.history_index = 0
        self.history_draft = ''
        self.matches = []
        self.dismissed = None
        self.drawn = False
        self.on_idle = None

    @property
    def available(self):
        return sys.stdin.isatty() and sys.stdout.isatty()

    def reset(self, text=''):
        self.text = text
        self.cursor = len(text)
        self.index = 0
        self.history_index = len(self.history)
        self.history_draft = text
        self.matches = []
        self.dismissed = None

    @contextmanager
    def active(self):
        if not self.available:
            yield
            return
        fd = sys.stdin.fileno()
        saved = termios.tcgetattr(fd)
        tty.setcbreak(fd, termios.TCSANOW)
        print('\x1b[?2004h', end='', flush=True)
        try:
            yield
        finally:
            print('\x1b[?2004l', end='', flush=True)
            termios.tcsetattr(fd, termios.TCSADRAIN, saved)

    def key(self, timeout):
        if not self.available:
            sleep(timeout)
            return None
        fd = sys.stdin.fileno()
        if not self.waiting:
            if not select.select([fd], [], [], timeout)[0]:
                return None
            self.waiting = os.read(fd, 4096)
            if not self.waiting:
                raise EOFError
        if self.waiting.startswith(b'\x1b'):
            escape_keys = _PASTE_ESCAPE_KEYS if self.pasting else _ESCAPE_KEYS
            while (self.waiting not in escape_keys
                   and any(seq.startswith(self.waiting) for seq in escape_keys)
                   and select.select([fd], [], [], 0.035)[0]):
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                self.waiting += chunk
            for seq, name in escape_keys.items():
                if self.waiting.startswith(seq):
                    self.waiting = self.waiting[len(seq):]
                    return name
            if not self.pasting:
                self.waiting = self.waiting[1:]
                return 'escape'
        byte = self.waiting[:1]
        self.waiting = self.waiting[1:]
        if self.pasting:
            return ('text', self.decoder.decode(byte).replace('\r', '\n'))
        special = {b'\n': 'enter', b'\r': 'enter', b'\t': 'tab', b'\x7f': 'backspace',
                   b'\x04': 'eof', b'\x07': 'detach', b'\x12': 'rename', b'\x15': 'clear', b'\x0b': 'clear_tail',
                   b'\x01': 'all_projects', b'\x02': 'current_branch', b'\x16': 'preview', b'\x17': 'all_worktrees'}
        return special.get(byte) or ('text', self.decoder.decode(byte))

    def edit(self, key):
        if key in ('paste_start', 'paste_end'):
            self.pasting = key == 'paste_start'
        elif key == 'escape' and self.matches:
            self.dismissed = self.text
            self.matches = []
        elif key in ('up', 'down') and self.matches:
            self.index = (self.index + (-1 if key == 'up' else 1)) % len(self.matches)
        elif key == 'tab' and self.matches:
            self.text, self.cursor = self.matches[self.index][:2]
            self.dismissed = self.text
            self.matches = []
        elif key in ('up', 'down'):
            if self.history_index == len(self.history):
                self.history_draft = self.text
            self.history_index = min(len(self.history), max(0, self.history_index + (-1 if key == 'up' else 1)))
            self.text = (self.history_draft if self.history_index == len(self.history)
                         else self.history[self.history_index])
            self.cursor = len(self.text)
        elif key in ('left', 'right'):
            self.cursor = min(len(self.text), max(0, self.cursor + (-1 if key == 'left' else 1)))
        elif key == 'backspace' and self.cursor:
            self.text = self.text[:self.cursor - 1] + self.text[self.cursor:]
            self.cursor -= 1
        elif key == 'clear':
            self.text, self.cursor = '', 0
        elif key == 'clear_tail':
            self.text = self.text[:self.cursor]
        elif key == 'newline' or isinstance(key, tuple):
            chars = '\n' if key == 'newline' else key[1]
            chars = ''.join(char for char in chars if char.isprintable() or char in '\n\t')
            self.text = self.text[:self.cursor] + chars + self.text[self.cursor:]
            self.cursor += len(chars)
        elif key == 'eof' and not self.text:
            raise EOFError

    def clear(self):
        if self.drawn:
            print('\r\x1b[2K\x1b[J', end='', flush=True)
            self.drawn = False

    def render(self, label):
        self.clear()
        width = max(8, os.get_terminal_size(sys.stdout.fileno()).columns // 2 - len(label) - 2)
        start = max(0, self.cursor - width + 2)
        visual = self.text[start:start + width].replace('\n', '↵').replace('\t', ' ')
        print(label + visual, end='', flush=True)
        if self.matches:
            for index, (candidate, _, *details) in enumerate(self.matches[:8]):
                display = candidate.rstrip()
                if details and len(display) + 1 < width:
                    display += ' ' + details[0][:width - len(display) - 1]
                print(f"\n{'›' if index == self.index else ' '} {display}", end='')
            print(f'\x1b[{min(8, len(self.matches))}A', end='')
        # Cursor position uses printable widths conservatively for common Chinese characters.
        from unicodedata import east_asian_width
        prefix = label + visual[:self.cursor - start]
        columns = sum(2 if east_asian_width(char) in {'W', 'F'} else 1 for char in prefix)
        print(f'\r\x1b[{columns}C', end='', flush=True)
        self.drawn = True

    def read(self, label, draft, candidates, *, cancel_on_escape=False):
        if not self.available:
            return input(label)
        self.reset(draft)
        with self.active():
            try:
                while True:
                    if self.on_idle is not None:
                        self.on_idle()
                    if not self.pasting and self.text != self.dismissed:
                        matches = candidates(self.text)[:8]
                        if matches != self.matches:
                            self.clear()
                            self.matches, self.index = matches, 0
                    if not self.drawn:
                        self.render(label)
                    key = self.key(1 if self.on_idle is not None else None)
                    if key is None:
                        continue
                    if key == 'escape' and cancel_on_escape and not self.pasting:
                        return None
                    if key == 'enter':
                        text = self.text
                        self.clear()
                        print(label + text)
                        return text
                    self.clear()
                    self.edit(key)
            finally:
                self.clear()
