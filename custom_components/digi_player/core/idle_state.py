"""Conservative persistence for a pending idle-standby deadline.

The journal deliberately uses a monotonic deadline scoped to the current boot.
After a reboot there is no trustworthy way to reconstruct elapsed monotonic
time, so a prior deadline is ignored and the amplifier remains on.
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Callable


class IdleDeadlineStateError(RuntimeError):
    """The deadline journal cannot safely be used."""


BootIdentifier = Callable[[], str]


class IdleDeadlineStore:
    """Atomically store one current-boot monotonic deadline in a private file."""

    def __init__(self, path: Path, *, boot_identifier: BootIdentifier) -> None:
        self._path = path
        self._boot_identifier = boot_identifier

    def arm(self, *, now: float, delay_seconds: float) -> float:
        if not math.isfinite(now) or not math.isfinite(delay_seconds) or delay_seconds < 0:
            raise IdleDeadlineStateError("idle deadline values are invalid")
        deadline = now + delay_seconds
        if not math.isfinite(deadline):
            raise IdleDeadlineStateError("idle deadline is invalid")
        boot_id = self._boot_identifier()
        if not isinstance(boot_id, str) or not boot_id:
            raise IdleDeadlineStateError("boot identifier is invalid")
        self._write({"version": 1, "boot_id": boot_id, "deadline_monotonic": deadline})
        return deadline

    def remaining(self, *, now: float) -> float | None:
        """Return the remaining same-boot interval, or ``None`` when not resumable."""
        if not math.isfinite(now):
            raise IdleDeadlineStateError("idle clock is invalid")
        try:
            raw = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as error:
            raise IdleDeadlineStateError("idle deadline cannot be read") from error
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as error:
            raise IdleDeadlineStateError("idle deadline is malformed") from error
        if not isinstance(data, dict) or set(data) != {"version", "boot_id", "deadline_monotonic"}:
            raise IdleDeadlineStateError("idle deadline schema is invalid")
        deadline = data.get("deadline_monotonic")
        if (
            data.get("version") != 1
            or not isinstance(data.get("boot_id"), str)
            or not isinstance(deadline, (int, float))
            or isinstance(deadline, bool)
            or not math.isfinite(deadline)
        ):
            raise IdleDeadlineStateError("idle deadline values are invalid")
        if data["boot_id"] != self._boot_identifier():
            return None
        return max(0.0, float(deadline) - now)

    def clear(self) -> None:
        try:
            self._path.unlink()
        except FileNotFoundError:
            return
        except OSError as error:
            raise IdleDeadlineStateError("idle deadline cannot be cleared") from error

    def _write(self, data: dict[str, object]) -> None:
        parent = self._path.parent
        temporary = parent / f".{self._path.name}.{os.getpid()}.tmp"
        try:
            parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                json.dump(data, file, separators=(",", ":"))
                file.write("\n")
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self._path)
        except OSError as error:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
            raise IdleDeadlineStateError("idle deadline cannot be written") from error
