"""Follow installer output without waiting on a descendant's pipe handles."""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path


def run_logged_process(
    command: list[str], cwd: Path, append_line: Callable[[str], None], *, popen: Callable[..., subprocess.Popen],
) -> int:
    # The caller supplies a command with its own enforced deadline. Its output
    # goes to a regular file so an inherited handle cannot delay completion.
    with tempfile.TemporaryDirectory(prefix='daygle-install-') as log_dir:
        log_path = Path(log_dir) / 'install.log'
        with log_path.open('wb') as output:
            process = popen(
                command, cwd=str(cwd), stdout=output, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, start_new_session=True,
            )

        pending = bytearray()
        with log_path.open('rb') as log:
            while True:
                returncode = process.poll()
                # Read only bytes present at this poll. Even a descendant
                # still writing after the command exits cannot prolong it.
                remaining = os.fstat(log.fileno()).st_size - log.tell()
                while remaining > 0 and (line := log.readline(remaining)):
                    remaining -= len(line)
                    pending.extend(line)
                    if line.endswith(b'\n'):
                        message = pending.decode('utf-8', errors='replace').rstrip()
                        if message:
                            append_line(message)
                        pending.clear()
                if returncode is not None:
                    message = pending.decode('utf-8', errors='replace').rstrip()
                    if message:
                        append_line(message)
                    return returncode
                time.sleep(0.25)
