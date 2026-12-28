"""Run digi-player's control core in-process, owning one serial port.

This is the object graph `digi-playerd` builds in `daemon.serve` -- state
observer, volume ramp, safe standby and preparation controller -- hosted inside
Home Assistant on a serial port (for example a Home Assistant Connect AUX-2's
RS-232 port) instead of in a separate daemon reached over HTTP. It offers the
same five operations as `DigiPlayerClient` and returns the same
`AmplifierStatus`, so the coordinator and entity work unchanged with either.

All safety behaviour (ceiling, safe start, ramp, coalescing, power interlock,
verified readback, fail-closed errors) lives in the vendored core. Nothing here
re-implements or relaxes it.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import TypeVar

from .api import AmplifierStatus, DigiPlayerError
from .core.arcam_fmj import PersistentArcamFmjTransport
from .core.controller import PreparationController
from .core.model import (
    AmplifierState,
    ControlError,
    OperationOutcome,
    PlaybackReadiness,
)
from .core.observer import StateObserver
from .core.profile import AmplifierProfile, default_sr250_profile_path, load_profile
from .core.standby import SafeStandbyController
from .core.volume import VolumeRampEngine

_T = TypeVar("_T")


def load_sr250_profile() -> AmplifierProfile:
    """Load the shipped SR250 profile. File I/O: run it in an executor."""
    return load_profile(default_sr250_profile_path())


class SerialBackend:
    """digi-player's controller on one serial port, owned by this process."""

    def __init__(
        self,
        port: str,
        profile: AmplifierProfile,
        *,
        transport_factory: Callable[[str], PersistentArcamFmjTransport] = (
            PersistentArcamFmjTransport
        ),
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        # The profile's own `serial_device` names the Pi's /dev/ttyUSB0. Here
        # the port comes from the config entry instead.
        self._transport = transport_factory(port)
        observer = StateObserver(
            self._transport,
            transition_interlock_seconds=profile.transition_interlock_seconds,
            clock=clock,
        )
        self._ramp = VolumeRampEngine(
            state_reader=observer.poll_locked,
            set_volume=self._transport.set_volume,
            maximum=profile.maximum_volume,
            upward_seconds=profile.ramp.upward_seconds,
            downward_seconds=profile.ramp.downward_seconds,
            minimum_upward_delta=profile.ramp.minimum_upward_delta,
            minimum_upward_seconds=profile.ramp.minimum_upward_seconds,
            maximum_step_delta=profile.ramp.maximum_step_delta,
            maximum_downward_step_delta=profile.ramp.maximum_downward_step_delta,
            minimum_interval_seconds=profile.ramp.minimum_command_interval_seconds,
            serial_lock=observer.lock,
            sleep=sleep,
            clock=clock,
        )
        standby = SafeStandbyController(
            state_reader=observer.poll_locked,
            ramp_to_zero=lambda: self._ramp.ramp_to_locked(0),
            power_off=self._transport.power_off,
            settling_seconds=profile.transition_interlock_seconds,
            record_power_transition=observer.record_power_transition_locked,
            sleep=sleep,
        )
        # No idle-deadline store: a pending standby is dropped when Home
        # Assistant restarts. That fails safe -- the amplifier is never put into
        # standby by a deadline from before the restart.
        self._controller = PreparationController(
            self._transport,
            profile.preparation_policy(),
            sleep=sleep,
            lock=observer.lock,
            state_reader=observer.poll_locked,
            record_power_transition=observer.record_power_transition_locked,
            set_volume=self._ramp.set_target,
            restore_volume=self._ramp.restore_last_nonzero_target,
            set_preparation_volume=self._ramp.ramp_to_locked,
            on_idle_expired=standby.standby,
            clock=clock,
        )

    async def start(self) -> None:
        """Open the serial port and take the first state reading."""
        try:
            await self._transport.start()
        except Exception as error:
            raise DigiPlayerError(f"could not open the amplifier's serial port: {error}") from error

    def add_state_listener(
        self, listener: Callable[[AmplifierState, bool], None]
    ) -> Callable[[], None]:
        """Hear the amplifier's own status reports as they arrive.

        Every knob turn and every step of a ramp, without waiting for a poll
        or for the serial lock a running ramp holds. Each report comes with
        the logical mute, which the controller sets as a mute or unmute fade
        starts, so the fade and its flag are shown together. Readiness is
        still decided only by the controller. Returns a remover.
        """
        return self._transport.add_state_listener(
            lambda report: listener(report, self._controller.muted)
        )

    async def close(self) -> None:
        """Let go of the amplifier for good, leaving its state untouched.

        Order matters: stop anything that could still command the amplifier
        before closing the port, and close it so it can never reopen.
        """
        await self._controller.close()
        await self._ramp.close()
        await self._transport.shutdown()

    async def get_state(self, timeout: float) -> AmplifierStatus:
        return await self._run(self._controller.playback_readiness(), timeout)

    async def prepare(self, timeout: float) -> AmplifierStatus:
        async def operation() -> PlaybackReadiness:
            await self._controller.prepare()
            return await self._controller.playback_readiness()

        status = await self._run(operation(), timeout)
        assert status is not None
        # Above the ceiling, prepare fades down to it rather than refusing; the
        # entity tells the listener so the quieter start is not a mystery.
        return replace(
            status, volume_reduced_from=self._controller.last_prepare_reduced_from
        )

    async def playback_stopped(self, timeout: float) -> None:
        await self._run(self._controller.playback_stopped(), timeout)

    async def power_off(self, timeout: float) -> None:
        """Safe standby now: fade to zero, discrete standby, verification."""
        await self._run(self._controller.standby_now(), timeout)

    async def set_volume(self, volume: int, timeout: float) -> AmplifierStatus:
        if not 0 <= volume <= 100:
            raise DigiPlayerError("volume must be within 0..100")

        async def operation() -> PlaybackReadiness:
            _require_applied(await self._controller.set_volume(volume))
            return await self._controller.playback_readiness()

        return await self._run(operation(), timeout)

    async def set_muted(self, muted: bool, timeout: float) -> AmplifierStatus:
        async def operation() -> PlaybackReadiness:
            _require_applied(await self._controller.set_muted(muted))
            return await self._controller.playback_readiness()

        return await self._run(operation(), timeout)

    async def _run(self, operation: Awaitable[_T], timeout: float) -> AmplifierStatus | None:
        # Every failure becomes DigiPlayerError, as with the HTTP client, so
        # the entity fails closed the same way whichever backend it has.
        try:
            async with asyncio.timeout(timeout):
                result = await operation
        except DigiPlayerError:
            raise
        except Exception as error:
            raise DigiPlayerError(f"amplifier operation failed: {error}") from error
        return None if result is None else _status(result)


def _require_applied(outcome: OperationOutcome) -> None:
    """Fail closed unless the amplifier reached the requested state.

    Mirrors digi-player's `ControlApi`: SUPERSEDED means a newer target is
    already on its way, which is success for the overtaken caller.
    """
    if outcome not in (OperationOutcome.COMPLETED, OperationOutcome.SUPERSEDED):
        raise ControlError(f"volume operation did not complete: {outcome.value}")


def _status(readiness: PlaybackReadiness) -> AmplifierStatus:
    """The same fields digi-playerd's HTTP API sends for `/v1/state`."""
    return AmplifierStatus(
        powered=readiness.powered,
        physical_power=readiness.amplifier.power,
        source=readiness.amplifier.source,
        volume=readiness.amplifier.volume,
        muted=readiness.muted,
        idle_standby_pending=readiness.idle_standby_pending,
    )
