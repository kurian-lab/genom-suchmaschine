"""Private subprocess entrypoint for trusted, allowlisted scientific clients.

Resource limits and Python write auditing are defense in depth, not an OS
sandbox. Native libraries and descendants are trusted; use a container for
untrusted clients or stronger network/filesystem isolation.
"""

import os
import resource
import runpy
import sys
from pathlib import Path


def main() -> None:
    script = sys.argv[1]
    sys.argv = sys.argv[1:]
    workspace = Path.cwd().resolve()
    resource.setrlimit(resource.RLIMIT_FSIZE, (32 * 1024 * 1024,) * 2)
    resource.setrlimit(resource.RLIMIT_AS, (4 * 1024 * 1024 * 1024,) * 2)
    resource.setrlimit(resource.RLIMIT_CPU, (120, 120))

    def check_write(value: object) -> None:
        if isinstance(value, int):
            return
        path = Path(os.fsdecode(value)).resolve()
        shared_lock = path.parent == Path("/tmp") and path.name.startswith("science-skills-") and path.suffix == ".lock"
        if not path.is_relative_to(workspace) and not shared_lock:
            raise PermissionError("Skill writes must remain inside its research workspace")

    def audit(event: str, args: tuple) -> None:
        if event == "open":
            path, mode, flags = args
            if (mode and any(char in mode for char in "wax+")) or flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC):
                check_write(path)
        elif event in {"os.mkdir", "os.remove", "os.rmdir", "os.chmod", "os.truncate"}:
            check_write(args[0])
        elif event in {"os.rename", "os.link", "os.symlink"}:
            check_write(args[0])
            check_write(args[1])

    sys.addaudithook(audit)
    runpy.run_path(script, run_name="__main__")


if __name__ == "__main__":
    main()
