"""What this process is done with goes back to the system.

It may have 512 MB. The C library keeps memory for the next time instead, and
keeps it apart for every thread that has had some, so whoever came last paid
for the backups and catalogues that were read before.
"""
from __future__ import annotations

import ctypes
import platform
import threading

_libc = ctypes.CDLL(None) if platform.libc_ver()[0] == "glibc" else None


#: Held by whatever may need half of it: a picture while it is decoded, and a
#: workbook while the process that reads it runs. Never for longer than that.
one_at_a_time = threading.Lock()


def large_blocks_go_back() -> None:
    """A megabyte and more, as soon as it is free. Said once, at the start."""
    if _libc:
        _libc.mallopt(-3, 1024 * 1024)        # M_MMAP_THRESHOLD


def give_back() -> None:
    """And what was in small pieces, after work that has had many of them."""
    if _libc:
        _libc.malloc_trim(0)
