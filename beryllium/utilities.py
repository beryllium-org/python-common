#
# Copyright 2025 BredOS
# Copyright 2026 Beryllium
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
#
# SPDX-License-Identifier: GPL-3.0-or-later

import json
import os
import shutil
from contextlib import suppress
import textwrap
import subprocess
from pathlib import Path
from threading import Lock
from functools import wraps
from time import monotonic, perf_counter
from typing import Callable, Any
from .logging import lrun, lp


class CommandStream:
    """One command's output and status, never the persistent daemon's pipes."""

    def __init__(self, elevator):
        self._elevator = elevator
        self.returncode = None

    @property
    def stdout(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is None:
            self.close()
        else:
            self.kill()

    def __iter__(self):
        return self

    def __next__(self) -> str:
        if self.returncode is not None:
            raise StopIteration
        try:
            frame = json.loads(self._elevator.proc.stdout.readline())
            if isinstance(frame, str):
                return frame
            if type(frame) is not int:
                raise ValueError("Invalid command status")
        except (ValueError, OSError) as exc:
            self.kill()
            raise RuntimeError("Lost the elevated command stream") from exc
        except KeyboardInterrupt:
            self.kill()
            raise
        self.returncode = frame
        self._elevator._busy.release()
        raise StopIteration

    def read(self) -> str:
        return "".join(self)

    def readline(self) -> str:
        return next(self, "")

    def readlines(self) -> list[str]:
        return list(self)

    def close(self) -> None:
        self.wait()

    def wait(self) -> int:
        for _ in self:
            pass
        assert self.returncode is not None
        return self.returncode

    def kill(self) -> None:
        if self.returncode is None:
            self.returncode = 130
            self._elevator._disconnect()


def debounce(wait):
    """
    Leading-edge rate limiter: the wrapped function runs at most once per
    `wait` seconds. Calls inside the window are DROPPED, not postponed —
    this is a throttle, not a trailing-edge debounce.
    """

    def decorator(func):
        last_time_called = 0
        lock = Lock()

        @wraps(func)
        def debounced(*args, **kwargs):
            nonlocal last_time_called
            with lock:
                elapsed = monotonic() - last_time_called
                remaining = wait - elapsed
                if remaining <= 0:
                    last_time_called = monotonic()
                    return func(*args, **kwargs)
                else:
                    return None

        return debounced

    return decorator


def time_fn(func: Callable) -> Callable:
    @wraps(func)
    def wrapped(*args, **kwargs) -> Any:
        start_time = perf_counter()  # More precise than time.time()
        result = func(*args, **kwargs)
        duration = perf_counter() - start_time
        lp(f"Function '{func.__name__}' took {duration:.4f} seconds to execute.")
        return result

    return wrapped


def catch_exceptions(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except Exception as e:
            lp(f"Exception in {func.__name__}: {e}", mode="error")
            raise e

    return wrapper


def detect_device() -> str:
    """Use the device tree model when available, falling back to DMI."""
    for path in (
        "/sys/firmware/devicetree/base/model",
        "/sys/class/dmi/id/product_name",
    ):
        with suppress(OSError):
            model = Path(path).read_text(errors="replace").rstrip("\n\x00")
            if model:
                return model
    return "unknown"


def detect_session_configuration() -> dict:
    """Report the configured display manager and the current desktop session."""
    manager = None
    with suppress(OSError, RuntimeError):
        service = Path("/etc/systemd/system/display-manager.service")
        manager = service.resolve(strict=True).stem
    return {
        "dm": manager,
        "de": os.getenv("XDG_CURRENT_DESKTOP", "").lower() or None,
        "is_wayland": os.getenv("XDG_SESSION_TYPE") == "wayland",
    }


def memory_info() -> dict[str, int]:
    """Memory counters reported in KiB by the kernel."""
    try:
        with open("/proc/meminfo") as stream:
            return {
                key.rstrip(":"): int(value)
                for key, value, *unit in map(str.split, stream)
                if unit == ["kB"]
            }
    except (OSError, ValueError):
        return {}


def get_ram_size(unit: str = "KB") -> int | float:
    kb = memory_info().get("MemTotal", 0)
    if unit == "KB":
        return kb
    if unit == "MB":
        return kb / 1024
    if unit == "GB":
        return kb / 1024 / 1024
    if unit == "bytes":
        return kb * 1024
    raise ValueError(f"Unsupported unit: {unit}")


def wrap_lines(lines: list, width: int) -> list:
    return [wrapped for line in lines for wrapped in textwrap.wrap(line, width)]


def match_filename(cut_filename: str, full_filenames: list) -> str | None:
    cut_lower = cut_filename.lower()
    matches = [
        path
        for path in full_filenames
        if os.path.basename(path).lower().startswith(cut_lower)
    ]
    return matches[0] if len(matches) == 1 else None


class Elevator:
    def __init__(self):
        self.proc = None
        self._busy = Lock()

    @property
    def spawned(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def _disconnect(self):
        proc, self.proc = self.proc, None
        self._busy.release()
        if proc is not None:
            for pipe in (proc.stdin, proc.stdout):
                if pipe is not None:
                    with suppress(OSError):
                        pipe.close()
            with suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=1)

    def _spawn(self):
        self.proc = subprocess.Popen(
            ["pkexec", "/usr/bin/python3", "-I", "-m", "beryllium._elevator"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        assert self.proc.stdout is not None
        if self.proc.stdout.readline() != "ready\n":
            raise RuntimeError("Authentication failed or elevator unavailable.")

    def run(self, cmd: str | list) -> CommandStream:
        """Run argv directly, or a legacy shell string. Consume before reusing."""
        request = json.dumps(cmd) + "\n"
        if not self._busy.acquire(blocking=False):
            raise RuntimeError("Previous elevated command is still active")
        try:
            if not self.spawned:
                self._spawn()
            assert self.proc is not None and self.proc.stdin is not None
            self.proc.stdin.write(request)
            self.proc.stdin.flush()
            return CommandStream(self)
        except BaseException:
            self._disconnect()
            raise


def cp(src_file, dst_dir, overwrite=True) -> None:
    """
    Copies `src_file` into `dst_dir`, creating directories if needed.

    Parameters:
    - src_file (str or Path): Path to the source file.
    - dst_dir (str or Path): Path to the destination directory.
    - overwrite (bool): If False, raises an error if file exists.

    Raises:
    - FileNotFoundError: If src_file does not exist.
    - FileExistsError: If destination file exists and overwrite is False.
    - OSError: For other I/O errors.
    """
    src_file = Path(src_file)
    dst_dir = Path(dst_dir)

    if not src_file.is_file():
        raise FileNotFoundError(f"Source file does not exist: {src_file}")

    try:
        dst_dir.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        raise OSError(f"Failed to create destination directory: {dst_dir}") from e

    dst_file = dst_dir / src_file.name

    if dst_file.exists() and not overwrite:
        raise FileExistsError(f"Destination file already exists: {dst_file}")

    try:
        shutil.copy2(src_file, dst_file)
    except Exception as e:
        raise OSError(f"Failed to copy file: {src_file} → {dst_file}") from e


def ls(path: str) -> list:
    """
    Lists entries in a directory, returning full Paths.

    Raises:
    - NotADirectoryError if the path is not a directory.
    - FileNotFoundError if the path does not exist.
    """
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Directory does not exist: {path}")
    if not p.is_dir():
        raise NotADirectoryError(f"Path is not a directory: {path}")

    return [entry.resolve() for entry in p.iterdir()]


def rm(file_path: str, missing_ok: bool = False):
    """
    Removes a single file.

    Parameters:
    - missing_ok (bool): if True, ignore if file does not exist.

    Raises:
    - FileNotFoundError if the file doesn't exist (unless missing_ok=True).
    - IsADirectoryError if it's actually a directory.
    - OSError for other I/O errors.
    """

    f = Path(file_path)
    if not f.exists():
        if missing_ok:
            return
        raise FileNotFoundError(f"File not found: {file_path}")
    if f.is_dir():
        raise IsADirectoryError(f"Expected file but got directory: {file_path}")

    try:
        f.unlink()
    except Exception as e:
        raise OSError(f"Failed to remove file: {file_path}") from e


def rmr(dir_path: str, missing_ok: bool = False):
    """
    Removes a directory and all contents recursively.

    Parameters:
    - missing_ok (bool): if True, ignore if directory doesn't exist.

    Raises:
    - NotADirectoryError if path exists but is not a directory.
    - FileNotFoundError if path is missing (unless missing_ok=True).
    - OSError for other errors.
    """

    d = Path(dir_path)
    if not d.exists():
        if missing_ok:
            return
        raise FileNotFoundError(f"Directory not found: {dir_path}")
    if not d.is_dir():
        raise NotADirectoryError(f"Expected directory but got file: {dir_path}")

    try:
        shutil.rmtree(d)
    except Exception as e:
        raise OSError(f"Failed to remove directory: {dir_path}") from e


def arm64_v9_or_later() -> bool:
    try:
        with open("/proc/cpuinfo") as f:
            lines = f.readlines()
    except OSError:
        return False

    for line in lines:
        if line.lower().startswith("features"):
            features = line.split(":", 1)[1].lower()
            # ARMv9 mandates FEAT_SVE (Scalable Vector Extension)
            return "sve2" in features
    return False
