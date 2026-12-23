"""A file somebody sent is read by a process of its own.

openpyxl and Pillow take what a file asks for: 8 KB of empty styles, or a small
picture whose notes all point at the same megabyte, took all the memory there
is. Rules for what a file may hold were got round again and again. This process
has so much memory and time and no more, and whatever goes wrong ends with it.
One at a time: the website and one of them are what there is room for.
"""
from __future__ import annotations

import errno
import os
import subprocess
import sys
import tempfile
from contextlib import contextmanager

from . import config, memory

_REFUSED, _TOO_MUCH = 3, 4            # anything else has nothing to do with the file


class Refused(Exception):
    """The file, and why: in words for whoever sent it."""


class TooMuch(Exception):
    """It needs more memory or time than there is for one."""


@contextmanager
def result(module: str, data: bytes, *args, seconds: int):
    """What `python -m module` makes of the data, as an open file. An OSError
    means that it could not do its work, whatever the data."""
    with memory.one_at_a_time, tempfile.TemporaryFile() as out:
        try:
            code = subprocess.run([sys.executable, "-W", "ignore", "-m", module, *map(str, args)],
                                  input=data, stdout=out, cwd=config.BASE_DIR, timeout=seconds).returncode
        except subprocess.TimeoutExpired:
            code = _TOO_MUCH
        out.seek(0)
        if code == _REFUSED:
            raise Refused(out.read().decode())
        # -9 is the system, which needed the memory for somebody else. Our own
        # limits end it with another signal, or without one
        if code == _TOO_MUCH or code < 0 and code != -9:
            raise TooMuch
        if code:
            raise OSError(f"{module} ended with {code}")
        yield out


def child(work, most_memory: int, seconds: int, most_out: int) -> None:
    """What that process does: `work(data, out)`, and it ends. Windows has no
    `resource`: there it is still a process that can be stopped."""
    try:
        import resource

        for what, most in ((resource.RLIMIT_DATA, most_memory), (resource.RLIMIT_FSIZE, most_out),
                           # should whoever waits for it be gone
                           (resource.RLIMIT_CPU, seconds)):
            last = most + (what == resource.RLIMIT_CPU)         # at the last second it is a -9, too
            its = resource.getrlimit(what)[1]     # asked for more than the system gives, it refuses
            if its != resource.RLIM_INFINITY:
                most, last = min(most, its), min(last, its)
            resource.setrlimit(what, (most, last))
        with open("/proc/self/oom_score_adj", "w") as f:      # and if one has to go, not the website
            f.write("1000")
    except (ImportError, OSError):
        pass
    out, code = sys.stdout.buffer, 0
    try:
        work(sys.stdin.buffer.read(), out)
        out.flush()
    except Refused as exc:
        out.write(str(exc).encode())
        out.flush()
        code = _REFUSED
    except MemoryError:
        code = _TOO_MUCH
    except OSError as exc:
        if exc.errno != errno.EFBIG:              # that is our limit, and a full disk is not
            raise
        code = _TOO_MUCH
    os._exit(code)                                # what could not be written is not tried again
