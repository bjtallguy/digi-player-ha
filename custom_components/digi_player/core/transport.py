"""The narrow transport boundary. Real serial support is intentionally absent."""

from __future__ import annotations

from typing import Protocol

from .model import AmplifierState


class AmplifierTransport(Protocol):
    """Feedback-capable operations needed by the SR250 preparation transaction."""

    async def query_state(self) -> AmplifierState: ...

    async def power_on(self) -> None: ...

    async def power_off(self) -> None: ...

    async def set_volume(self, volume: int) -> None: ...

    async def select_source(self, source: str) -> None: ...
