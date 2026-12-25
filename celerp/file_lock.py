# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""An exclusive operating-system lock on an open file."""
from __future__ import annotations

import errno
import os

_HELD = {errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES, errno.EDEADLK}


def lock_exclusive(fd: int, *, wait: bool = True) -> bool:
    """Lock ``fd`` exclusively until it is closed or its process ends, however it ends. Without
    ``wait``, False when another holder has it. Windows has no flock; it locks the file's first
    byte instead."""
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if wait or exc.errno not in _HELD:
            raise
        return False
    return True
