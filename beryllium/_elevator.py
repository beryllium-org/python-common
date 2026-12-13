# Copyright 2026 Beryllium
# SPDX-License-Identifier: GPL-3.0-or-later

"""Private pkexec worker. One JSON request, output strings, then an exit code."""

import json
import os
import select
import signal
import subprocess
import sys
from threading import Thread


def run(cmd):
    with subprocess.Popen(
        cmd,
        shell=isinstance(cmd, str),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        start_new_session=True,
    ) as child:
        try:
            assert child.stdout is not None
            for line in child.stdout:
                print(json.dumps(line), flush=True)
            return child.wait()
        except (KeyboardInterrupt, BrokenPipeError):
            # Only the privileged worker can signal the elevated process group.
            try:
                os.killpg(child.pid, signal.SIGINT)
            except ProcessLookupError:
                pass
            raise


def watch_client():
    # Also interrupt a silent child when the client closes its request pipe.
    poll = select.poll()
    poll.register(sys.stdin, select.POLLHUP)
    poll.poll()
    os.kill(os.getpid(), signal.SIGINT)


def main():
    print("ready", flush=True)
    for request in sys.stdin:
        try:
            status = run(json.loads(request))
        except (OSError, ValueError) as exc:
            if isinstance(exc, BrokenPipeError):
                raise
            print(json.dumps(str(exc) + "\n"), flush=True)
            status = 1
        print(status, flush=True)


if __name__ == "__main__":
    Thread(target=watch_client, daemon=True).start()
    try:
        main()
    except (KeyboardInterrupt, BrokenPipeError):
        sys.exit(130)
