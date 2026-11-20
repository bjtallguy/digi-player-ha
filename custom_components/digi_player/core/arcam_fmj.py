"""SR250 transport adapter using the existing ``arcam-fmj`` command-line tool."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from .model import AmplifierState, ControlError

_LOGGER = logging.getLogger(__name__)

#: Called with a fresh four-field state whenever the amplifier reports a change.
StateListener = Callable[[AmplifierState], None]

_POWER = re.compile(r"'POWER': (True|False)")
_SOURCE = re.compile(r"'SOURCE': <SourceCodes\.([A-Z0-9]+):")
_VOLUME = re.compile(r"'VOLUME': ([0-9]+)")
_MUTE = re.compile(r"'MUTE': (True|False)")


@dataclass(frozen=True, slots=True)
class CommandResult:
    """The limited command result needed to turn transport failure into ControlError."""

    returncode: int
    stdout: str
    stderr: str


Runner = Callable[[Sequence[str], float], Awaitable[CommandResult]]


async def run_command(arguments: Sequence[str], timeout_seconds: float) -> CommandResult:
    """Run a fixed argument vector; no shell is involved."""
    process: asyncio.subprocess.Process | None = None
    try:
        process = await asyncio.create_subprocess_exec(
            *arguments,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout_seconds)
    except TimeoutError as error:
        if process is not None and process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.communicate(), timeout=1)
            except TimeoutError:
                process.kill()
                await process.communicate()
        raise ControlError("arcam-fmj command timed out") from error
    return CommandResult(process.returncode or 0, stdout.decode(), stderr.decode())


class ArcamFmjTransport:
    """Feedback-capable SR250 operations used by ``PreparationController``."""

    def __init__(
        self,
        serial_device: str,
        *,
        executable: str = "/home/sendspin/.local/bin/arcam-fmj",
        timeout_seconds: float = 5.0,
        runner: Runner = run_command,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        self._executable = executable
        self._serial_device = serial_device
        self._timeout_seconds = timeout_seconds
        self._runner = runner

    async def query_state(self) -> AmplifierState:
        result = await self._run()
        return parse_state(result.stdout)

    async def power_on(self) -> None:
        await self._run("--power-on")

    async def power_off(self) -> None:
        """Send the SR250's discrete standby command.

        This adapter method is intentionally not wired into the daemon's idle
        action until the command has passed its separately approved bench test.
        """
        await self._run("--power-off")

    async def set_volume(self, volume: int) -> AmplifierState | None:
        if not 0 <= volume <= 100:
            raise ControlError("requested volume is outside the supported range")
        result = await self._run("--volume", str(volume))
        return parse_state(result.stdout) if result.stdout.strip() else None

    async def select_source(self, source: str) -> None:
        if not re.fullmatch(r"[A-Z0-9]+", source):
            raise ControlError("source must use the SR250 source-code form")
        await self._run("--source", source)

    async def _run(self, *operation: str) -> CommandResult:
        arguments = (
            self._executable,
            "state",
            "--serial",
            self._serial_device,
            *operation,
        )
        result = await self._runner(arguments, self._timeout_seconds)
        if result.returncode != 0:
            raise ControlError("arcam-fmj command failed")
        return result


def parse_state(output: str) -> AmplifierState:
    """Parse only fields the controller can validate; reject ambiguity or absence."""
    power = _required(_POWER, output, "POWER") == "True"
    source = _required(_SOURCE, output, "SOURCE")
    volume = int(_required(_VOLUME, output, "VOLUME"))
    muted = _required(_MUTE, output, "MUTE") == "True"
    return AmplifierState(power=power, source=source, volume=volume, muted=muted)


def _required(pattern: re.Pattern[str], output: str, field: str) -> str:
    matches = pattern.findall(output)
    if len(matches) != 1:
        raise ControlError(f"SR250 state query has no unambiguous {field} value")
    return matches[0]


PersistentDependencies = tuple[Any, Any, Any, Any, Any]
PersistentDependencyLoader = Callable[[], PersistentDependencies]


def _load_persistent_dependencies() -> PersistentDependencies:
    """Import the pinned Arcam client only in the installed daemon process."""
    try:
        from arcam.fmj.client import ClientContext, ClientSerial
        from arcam.fmj.codecs import SourceCodes
        from arcam.fmj.commands import CommandCodes
        from arcam.fmj.state import State
    except ImportError as error:
        raise ControlError("persistent arcam-fmj client is unavailable") from error
    return ClientSerial, ClientContext, State, SourceCodes, CommandCodes


class PersistentArcamFmjTransport:
    """Long-lived, feedback-capable SR250 serial transport.

    The command-line adapter above opens and closes a client for every
    operation.  This transport keeps one library client alive, preserving the
    same fixed SR250 protocol while making a four-field fresh observation take
    tens rather than thousands of milliseconds on the bench hardware.
    """

    def __init__(
        self,
        serial_device: str,
        *,
        zone: int = 1,
        dependency_loader: PersistentDependencyLoader = _load_persistent_dependencies,
    ) -> None:
        self._serial_device = serial_device
        self._zone = zone
        self._load_dependencies = dependency_loader
        self._client: Any | None = None
        self._client_context: Any | None = None
        self._state: Any | None = None
        self._source_codes: Any | None = None
        self._command_codes: Any | None = None
        self._shut_down = False
        self._state_listeners: list[StateListener] = []
        self._packet_subscription: Any | None = None
        self._notify_pending = False

    def add_state_listener(self, listener: StateListener) -> Callable[[], None]:
        """Hear about every power, source, volume or mute report, as it arrives.

        The SR250 sends a status packet for each front-panel change and for
        each command it carries out. Passing those on lets a front end follow
        the knob and our own ramps live, rather than on its next poll (bench,
        2026-11-20: Music Assistant's slider trailed the amplifier). Nothing
        is sent to the amplifier and the serial lock is not taken.

        Packets arriving together (a four-field query, say) produce one call.
        Returns a function that removes the listener.
        """
        self._state_listeners.append(listener)

        def remove() -> None:
            if listener in self._state_listeners:
                self._state_listeners.remove(listener)

        return remove

    def _on_packet(self, packet: Any) -> None:
        commands = self._command_codes
        if commands is None or getattr(packet, "zn", None) != self._zone:
            return
        if getattr(packet, "cc", None) not in (
            commands.POWER,
            commands.CURRENT_SOURCE,
            commands.VOLUME,
            commands.MUTE,
        ):
            return
        if self._notify_pending or not self._state_listeners:
            return
        self._notify_pending = True
        # Deferred, so the library's own State listener -- run from the same
        # packet -- has recorded the value before it is read here.
        asyncio.get_running_loop().call_soon(self._notify_state_listeners)

    def _notify_state_listeners(self) -> None:
        self._notify_pending = False
        state = self._state
        if state is None:
            return
        source = state.get_source()
        observed = AmplifierState(
            power=state.get_power(),
            source=source.name if source is not None else None,
            volume=state.get_volume(),
            muted=state.get_mute(),
        )
        for listener in list(self._state_listeners):
            try:
                listener(observed)
            except Exception:
                _LOGGER.exception("amplifier state listener failed")

    async def start(self) -> None:
        if self._shut_down:
            raise ControlError("persistent arcam-fmj transport has been shut down")
        if self._client is not None:
            return
        client_serial, client_context, state_type, source_codes, command_codes = self._load_dependencies()
        client = client_serial(self._serial_device)
        context = client_context(client)
        state = state_type(client, self._zone)
        context_started = False
        state_started = False
        try:
            await context.__aenter__()
            context_started = True
            await state.__aenter__()
            state_started = True
            # arcam.fmj's State was built for full-featured Arcam AVRs and
            # registers a background task that continuously polls a much
            # wider command set (IMAX Enhanced, tuner presets, now-playing
            # metadata, ...) than this profile parses. The SR250 is a plain
            # stereo integrated amp and doesn't support most of it, so those
            # polls time out and retry on the one shared serial line this
            # transport's own commands use, adding unbounded, unrelated
            # latency to every operation -- including mid-preparation.
            #
            # That first pass is not pure overhead, though: it is also the
            # only thing that ever triggers AMX Duet device-model discovery,
            # which State.set_source/set_power need to pick their real
            # command variant. A first attempt at disabling the poller
            # before this pass ran skipped that discovery entirely, and
            # every source change silently fell back to an RC5 IR-simulation
            # path this SR250 doesn't accept -- found the hard way (V1-11,
            # 2026-08-25) as a cold-start failure right at source-select,
            # after everything upstream of it had already succeeded. A
            # second attempt at reimplementing the AMX Duet exchange
            # directly, to skip the wider first pass, broke the connection
            # outright (found immediately: even a plain status query then
            # failed). So the one proven-working first pass is kept exactly
            # as it always ran; only the *repeat* passes are cut off, since
            # those are what compete with this transport's own commands for
            # the one shared serial line.
            await state.update()
            client.unregister_update_provider(state.get_update_tasks)
            for command in (
                command_codes.POWER,
                command_codes.CURRENT_SOURCE,
                command_codes.VOLUME,
                command_codes.MUTE,
            ):
                await client.request(self._zone, command, bytes([0xF0]))
        except Exception as error:
            try:
                if state_started:
                    await state.__aexit__(None, None, None)
            finally:
                if context_started:
                    await context.__aexit__(None, None, None)
            raise ControlError("persistent arcam-fmj client could not start") from error
        self._client = client
        self._client_context = context
        self._state = state
        self._source_codes = source_codes
        self._command_codes = command_codes
        # A client without `listen` (an older library, or a test double) only
        # loses live reports; polling still works.
        listen = getattr(client, "listen", None)
        if listen is not None:
            subscription = listen(self._on_packet)
            subscription.__enter__()
            self._packet_subscription = subscription

    async def shutdown(self) -> None:
        """Close for good, for a host that outlives this transport.

        ``close()`` is also the self-healing reset, so the next call reopens the
        port. After ``shutdown()``, every call fails instead. Once its host has
        unloaded, this transport must never become a second owner of the
        serial line.
        """
        self._shut_down = True
        await self.close()

    async def close(self) -> None:
        subscription, self._packet_subscription = self._packet_subscription, None
        if subscription is not None:
            subscription.__exit__(None, None, None)
        state, context = self._state, self._client_context
        self._client = self._client_context = self._state = None
        self._source_codes = self._command_codes = None
        if state is not None:
            await state.__aexit__(None, None, None)
        if context is not None:
            await context.__aexit__(None, None, None)

    async def query_state(self) -> AmplifierState:
        client, state, commands = await self._ensure_started()
        try:
            for command in (
                commands.POWER,
                commands.CURRENT_SOURCE,
                commands.VOLUME,
                commands.MUTE,
            ):
                await client.request(self._zone, command, bytes([0xF0]))
            source = state.get_source()
            return AmplifierState(
                power=state.get_power(),
                source=source.name if source is not None else None,
                volume=state.get_volume(),
                muted=state.get_mute(),
            )
        except Exception as error:
            await self._reset_after_failure()
            raise ControlError("persistent arcam-fmj state query failed") from error

    async def power_on(self) -> None:
        _, state, _ = await self._ensure_started()
        try:
            await state.set_power(True)
        except Exception as error:
            await self._reset_after_failure()
            raise ControlError("persistent arcam-fmj power-on failed") from error

    async def power_off(self) -> None:
        _, state, _ = await self._ensure_started()
        try:
            await state.set_power(False)
        except Exception as error:
            await self._reset_after_failure()
            raise ControlError("persistent arcam-fmj power-off failed") from error

    async def set_volume(self, volume: int) -> AmplifierState:
        if not 0 <= volume <= 100:
            raise ControlError("requested volume is outside the supported range")
        _, state, _ = await self._ensure_started()
        try:
            await state.set_volume(volume)
        except Exception as error:
            await self._reset_after_failure()
            raise ControlError("persistent arcam-fmj volume command failed") from error
        return await self.query_state()

    async def select_source(self, source: str) -> None:
        _, state, _ = await self._ensure_started()
        if not re.fullmatch(r"[A-Z0-9]+", source):
            raise ControlError("source must use the SR250 source-code form")
        try:
            await state.set_source(self._source_codes[source])
        except Exception as error:
            await self._reset_after_failure()
            raise ControlError("persistent arcam-fmj source command failed") from error

    async def _ensure_started(self) -> tuple[Any, Any, Any]:
        # A prior operation may have found the connection dead (unplugged
        # RS-232, USB-serial dropout, ...) and reset us to the unstarted
        # state below via `_reset_after_failure`. Reopening here -- instead
        # of only ever reopening in `serve()`'s one explicit `start()` call
        # -- is what lets the daemon self-heal after a real disconnect
        # instead of failing every command identically until a manual
        # `systemctl restart` (found on the bench, V1-11 case 8, 2026-08-25;
        # see docs/v2-review-brief.md).
        if self._client is None:
            await self.start()
        if self._client is None or self._state is None or self._command_codes is None:
            raise ControlError("persistent arcam-fmj client is not started")
        return self._client, self._state, self._command_codes

    async def _reset_after_failure(self) -> None:
        # `close()` clears our own fields before it awaits the library's
        # teardown, so a failure inside that teardown (the connection is
        # already broken; closing it can itself raise) still leaves us in
        # the correct not-started state for the next `_ensure_started` to
        # reopen from. This call itself always fails closed: we report the
        # triggering error to the caller, never this cleanup's own.
        try:
            await self.close()
        except Exception:
            pass
