"""Linux pidfds, including Python builds that omit os.pidfd_open."""

import ctypes
import os
import sys


def open_pidfd(pid: int) -> int | None:
    if sys.platform != "linux":
        return None
    if hasattr(os, "pidfd_open"):
        return os.pidfd_open(pid)
    libc = ctypes.CDLL(None, use_errno=True)
    # pidfd_open is syscall 434 in Linux's common and x86-64 syscall tables.
    result = libc.syscall(ctypes.c_long(434), ctypes.c_int(pid), ctypes.c_uint(0))
    if result < 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return result
