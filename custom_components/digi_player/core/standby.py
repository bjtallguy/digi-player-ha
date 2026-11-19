"""State-aware idle standby transaction, kept transport-agnostic for validation."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from .model import AmplifierState, ControlError, OperationOutcome

StateReader = Callable[[], Awaitable[AmplifierState]]
RampToZero = Callable[[], Awaitable[OperationOutcome]]
PowerOff = Callable[[], Awaitable[None]]
PowerTransitionRecorder = Callable[[], Awaitable[None]]
Sleep = Callable[[float], Awaitable[None]]


class SafeStandbyController:
    def __init__(self, *, state_reader: StateReader, ramp_to_zero: RampToZero,
                 power_off: PowerOff, settling_seconds: float,
                 sleep: Sleep = asyncio.sleep, lock: asyncio.Lock | None = None,
                 record_power_transition: PowerTransitionRecorder | None = None) -> None:
        self._read = state_reader; self._ramp = ramp_to_zero; self._power_off = power_off
        self._settling = settling_seconds; self._sleep = sleep; self._lock = lock or asyncio.Lock()
        self._record_power_transition = record_power_transition

    async def standby(self) -> None:
        async with self._lock:
            before = await self._read()
            if before.power is not True:
                return
            if before.volume != 0:
                outcome = await self._ramp()
                if outcome is not OperationOutcome.COMPLETED:
                    raise ControlError("refusing standby because zero-volume ramp failed")
            zero = await self._read()
            if zero.power is not True or zero.volume != 0:
                raise ControlError("refusing standby without verified zero volume")
            await self._power_off()
            if self._record_power_transition is not None:
                await self._record_power_transition()
            await self._sleep(self._settling)
            after = await self._read()
            if after.power is not False:
                raise ControlError("amplifier did not verify standby")
