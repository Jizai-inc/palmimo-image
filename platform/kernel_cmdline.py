"""Plan and apply the optional memory cgroup kernel argument."""

from __future__ import annotations

import os
import re
import stat
import sys
import tempfile
from pathlib import Path


ARGUMENT = b"cgroup_enable=memory"


def memory_cgroup_update(path: Path) -> bytes | None:
    """Return replacement bytes, or None when enabled; reject unrepairable inputs."""
    data = path.read_bytes()
    boundary = re.search(rb"[\r\n]", data)
    first, tail = (data[: boundary.start()], data[boundary.start() :]) if boundary else (data, b"")
    if not first.strip() or tail.strip():
        raise ValueError("cmdline.txt must have one nonempty first line followed only by whitespace")
    if ARGUMENT in first.split():
        return None
    updated = first + b" " + ARGUMENT + tail
    if not os.access(path, os.W_OK) or not os.access(path.parent, os.W_OK):
        raise PermissionError("cmdline.txt or its directory is not writable")
    filesystem = os.statvfs(path.parent)
    if filesystem.f_flag & os.ST_RDONLY:
        raise OSError("cmdline.txt filesystem is read-only")
    free = filesystem.f_bfree if os.geteuid() == 0 else filesystem.f_bavail
    if free * filesystem.f_frsize < len(updated):
        raise OSError("cmdline.txt filesystem has insufficient free space")
    return updated


def enable_memory_cgroup(path: Path) -> bool:
    updated = memory_cgroup_update(path)
    if updated is None:
        return False
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".cmdline.")
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(updated)
            output.flush()
            os.fchmod(output.fileno(), stat.S_IMODE(path.stat().st_mode))
            os.fsync(output.fileno())
        os.replace(temporary, path)
        try:
            directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        except OSError:
            pass
        else:
            try:
                os.fsync(directory_fd)
            except OSError:
                pass
            finally:
                os.close(directory_fd)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return True


def main() -> int:
    try:
        if enable_memory_cgroup(Path(sys.argv[1])):
            print("updated")
    except (OSError, ValueError) as exc:
        print(f"warning: memory cgroup argument unchanged: {exc}".replace("\n", " "), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
