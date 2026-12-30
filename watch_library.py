"""One inotify instance for the whole library, including new subfolders."""

import ctypes
import os
import select
import struct
import subprocess
import time
import sys
from pathlib import Path
from live_sync import EXTENSIONS, UNIT, inventory

CLOSE_WRITE = 8
MOVED_FROM = 64
MOVED_TO = 128
CREATE = 256
DELETE = 512
DELETE_SELF = 1024
MOVE_SELF = 2048
OVERFLOW = 16384
DIRECTORY = 0x40000000
WATCH = CLOSE_WRITE | MOVED_FROM | MOVED_TO | CREATE | DELETE | DELETE_SELF | MOVE_SELF
EVENT = struct.Struct("iIII")
lib = ctypes.CDLL(None, use_errno=True)


def checked(value):
    if value < 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
    return value


def events(buffer):
    offset = 0
    while offset < len(buffer):
        _, flags, _, length = EVENT.unpack_from(buffer, offset)
        offset += EVENT.size
        name = os.fsdecode(buffer[offset : offset + length].split(b"\0", 1)[0])
        offset += length
        if flags & (OVERFLOW | MOVE_SELF | DELETE_SELF):
            yield True
        elif name and not name.startswith((".", "~")):
            if flags & DIRECTORY:
                yield True
            elif name.lower().endswith(tuple(EXTENSIONS)):
                yield False


def main():
    fd = checked(lib.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK))
    rebuild = pending = True
    poll = time.monotonic() + 120
    rescan = time.monotonic() + 900
    while True:
        if rebuild:
            # Re-register before scanning. Events received during export stay queued.
            old = fd
            fd = checked(lib.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK))
            _, folders = inventory()
            for folder in folders:
                try:
                    checked(lib.inotify_add_watch(fd, os.fsencode(folder), WATCH))
                except FileNotFoundError:
                    pass
            os.close(old)
            rebuild = False
        if pending:
            subprocess.run(
                ["systemctl", "--user", "start", UNIT + ".service"], check=True
            )
            pending = False
        if time.monotonic() >= poll:
            subprocess.run(
                [sys.executable, "-B", Path(__file__).with_name("live_sync.py"), "poll"]
            )
            poll = time.monotonic() + 120
        if time.monotonic() >= rescan:
            rebuild = pending = True
            rescan = time.monotonic() + 900
            continue
        if not select.select(
            [fd], [], [], max(0, min(poll, rescan) - time.monotonic())
        )[0]:
            continue
        time.sleep(0.35)
        while True:
            try:
                data = os.read(fd, 262144)
            except BlockingIOError:
                break
            for structural in events(data):
                rebuild |= structural
                pending = True


if __name__ == "__main__":
    main()
