"""The in-process serial backend, against a simulated SR250 in virtual time.

These check the wiring, not the core's own rules, which digi-player tests
in depth: the backend must reach the core's behaviour (safe start, ceiling,
ramp, mute as a ramp to zero, idle standby), report it in the same shape as
digi-playerd's HTTP API, fail closed, and let go of the port for good on close.

The integration package is assembled without running its `__init__`, which
would import Home Assistant (see test_api.py).
"""

from __future__ import annotations

import asyncio
import importlib
import sys
import types
import unittest
from pathlib import Path

_PACKAGE_DIR = Path(__file__).resolve().parents[1] / "custom_components" / "digi_player"
_PACKAGE = "digi_player_under_test"


def _import(module: str):
    if _PACKAGE not in sys.modules:
        package = types.ModuleType(_PACKAGE)
        package.__path__ = [str(_PACKAGE_DIR)]
        sys.modules[_PACKAGE] = package
    return importlib.import_module(f"{_PACKAGE}.{module}")


backend_module = _import("backend")
api = _import("api")
model = _import("core.model")


class VirtualClock:
    """Monotonic time advanced only by requested sleeps; long sleeps are held."""

    def __init__(self, *, hold_above: float = 60) -> None:
        self.now = 1_000.0
        self._hold_above = hold_above
        self._held: list[asyncio.Event] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        if seconds > self._hold_above:
            gate = asyncio.Event()
            self._held.append(gate)
            await gate.wait()
        self.now += max(0.0, seconds)
        await asyncio.sleep(0)

    async def wait_until_held(self) -> None:
        for _ in range(200):
            if self._held:
                return
            await asyncio.sleep(0)
        raise AssertionError("no long sleep was ever started")

    def release_held(self) -> None:
        for gate in self._held:
            gate.set()
        self._held.clear()


class FakeSerialTransport:
    """An SR250 on a serial port: commands take effect, queries report them."""

    def __init__(self, port: str) -> None:
        self.port = port
        self.power: bool | None = False
        self.source: str | None = "STB"
        self.volume: int | None = 0
        self.muted: bool | None = False
        self.volume_writes: list[int] = []
        self.power_commands: list[bool] = []
        self.started = False
        self.shut_down = False
        self.query_error: Exception | None = None

    async def start(self) -> None:
        if self.shut_down:
            raise model.ControlError("shut down")
        self.started = True

    async def shutdown(self) -> None:
        self.shut_down = True

    async def close(self) -> None:
        pass

    async def query_state(self):
        if self.shut_down:
            raise model.ControlError("shut down")
        if self.query_error is not None:
            raise self.query_error
        return model.AmplifierState(self.power, self.source, self.volume, self.muted)

    async def power_on(self) -> None:
        self.power_commands.append(True)
        self.power = True

    async def power_off(self) -> None:
        self.power_commands.append(False)
        self.power = False

    async def set_volume(self, volume: int) -> None:
        self.volume_writes.append(volume)
        self.volume = volume

    async def select_source(self, source: str) -> None:
        self.source = source


class SerialBackendTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.clock = VirtualClock()
        self.transports: list[FakeSerialTransport] = []

        def factory(port: str) -> FakeSerialTransport:
            transport = FakeSerialTransport(port)
            self.transports.append(transport)
            return transport

        self.backend = backend_module.SerialBackend(
            "esphome-hass://esphome/entry?port_name=RS-232+Port+1",
            backend_module.load_sr250_profile(),
            transport_factory=factory,
            sleep=self.clock.sleep,
            clock=self.clock,
        )
        self.amp = self.transports[0]
        await self.backend.start()

    async def asyncTearDown(self) -> None:
        await self.backend.close()

    async def test_port_comes_from_the_entry_not_the_profile(self) -> None:
        self.assertEqual(
            self.amp.port, "esphome-hass://esphome/entry?port_name=RS-232+Port+1"
        )

    async def test_state_in_standby_is_not_ready(self) -> None:
        status = await self.backend.get_state(5)
        self.assertEqual(
            status,
            api.AmplifierStatus(
                powered=False, physical_power=False, source="STB", volume=0,
                muted=False, idle_standby_pending=False,
            ),
        )

    async def test_prepare_powers_on_at_the_safe_start_volume(self) -> None:
        status = await self.backend.prepare(90)
        self.assertTrue(status.powered)
        self.assertEqual(self.amp.power_commands, [True])
        self.assertEqual(status.volume, 25)

    async def test_volume_is_capped_and_ramped(self) -> None:
        await self.backend.prepare(90)
        self.amp.volume_writes.clear()

        status = await self.backend.set_volume(90, 20)

        self.assertEqual(status.volume, 65)
        self.assertEqual(max(self.amp.volume_writes), 65)
        steps = [25, *self.amp.volume_writes]
        self.assertLessEqual(max(b - a for a, b in zip(steps, steps[1:])), 2)

    async def test_mute_ramps_to_zero_and_unmute_restores(self) -> None:
        await self.backend.prepare(90)
        await self.backend.set_volume(40, 20)

        muted = await self.backend.set_muted(True, 20)
        self.assertTrue(muted.muted)
        self.assertEqual(muted.volume, 0)

        unmuted = await self.backend.set_muted(False, 20)
        self.assertFalse(unmuted.muted)
        self.assertEqual(unmuted.volume, 40)

    async def test_playback_stopped_leads_to_standby_after_the_idle_window(self) -> None:
        await self.backend.prepare(90)
        await self.backend.playback_stopped(20)
        self.assertTrue((await self.backend.get_state(5)).idle_standby_pending)

        await self.clock.wait_until_held()
        self.clock.release_held()
        for _ in range(200):
            if self.amp.power is False:
                break
            await asyncio.sleep(0)
        self.assertFalse(self.amp.power)
        self.assertEqual(self.amp.volume, 0)

    async def test_power_off_fades_to_zero_then_standby_now(self) -> None:
        await self.backend.prepare(90)
        await self.backend.set_volume(40, 20)
        self.amp.volume_writes.clear()

        await self.backend.power_off(60)

        self.assertFalse(self.amp.power)
        self.assertEqual(self.amp.volume_writes[-1], 0)
        steps = [40, *self.amp.volume_writes]
        self.assertLessEqual(max(a - b for a, b in zip(steps, steps[1:])), 2)
        status = await self.backend.get_state(5)
        self.assertFalse(status.powered)
        self.assertFalse(status.idle_standby_pending)

    async def test_playback_started_cancels_the_idle_timer_without_commands(self) -> None:
        await self.backend.prepare(90)
        await self.backend.playback_stopped(20)
        await self.clock.wait_until_held()
        writes, powers = list(self.amp.volume_writes), list(self.amp.power_commands)

        await self.backend.playback_started(20)
        self.clock.release_held()
        for _ in range(100):
            await asyncio.sleep(0)

        self.assertTrue(self.amp.power)
        self.assertEqual(self.amp.volume_writes, writes)
        self.assertEqual(self.amp.power_commands, powers)
        self.assertFalse((await self.backend.get_state(5)).idle_standby_pending)

    async def test_failures_surface_as_digi_player_errors(self) -> None:
        self.amp.query_error = OSError("serial link down")
        with self.assertRaises(api.DigiPlayerError):
            await self.backend.get_state(5)

    async def test_out_of_range_volume_is_refused_before_the_core(self) -> None:
        with self.assertRaises(api.DigiPlayerError):
            await self.backend.set_volume(101, 20)
        self.assertEqual(self.amp.volume_writes, [])

    async def test_close_cancels_pending_standby_and_releases_the_port(self) -> None:
        await self.backend.prepare(90)
        await self.backend.playback_stopped(20)
        await self.clock.wait_until_held()

        await self.backend.close()
        self.clock.release_held()
        for _ in range(50):
            await asyncio.sleep(0)

        self.assertTrue(self.amp.shut_down)
        self.assertEqual(self.amp.power_commands, [True])
        with self.assertRaises(api.DigiPlayerError):
            await self.backend.get_state(5)


if __name__ == "__main__":
    unittest.main()
