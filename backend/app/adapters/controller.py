"""Simulated PLC / signal controller adapter.

The real plant would talk to a PLC over a field bus. Here the adapter
pretends to be that controller: the engine hands it the desired signals
and the adapter reports what the (simulated) hardware did.

Behaviour is set per junction through POST /api/controller/ack and is how
evaluators exercise the desired-vs-actual invariant:

* AUTO    — acknowledge immediately; the signals apply at once.
* NACK    — explicitly reject the command; actual signals stay put.
* OFFLINE — no response at all; the service's command timeout fires and
  the junction enters DEGRADED.
* DELAYED — acknowledge after ``delay_ms``. If the delay exceeds the
  command timeout the junction first goes DEGRADED, then recovers when
  the late ACK finally arrives — exactly the race the spec wants visible.
"""

from __future__ import annotations

import asyncio

from ..domain.engine import ControllerPort
from ..domain.models import ControllerBehavior, Direction, Signal


class SimulatedController(ControllerPort):
    def __init__(
        self,
        behavior: ControllerBehavior = ControllerBehavior.AUTO,
        delay_ms: int = 0,
    ):
        self.behavior = behavior
        self.delay_ms = delay_ms
        # Set by the service: called with (junction_id) when a delayed ACK
        # finally lands. None when the service has not wired it yet.
        self.on_applied = None

    async def send(
        self, junction_id: str, desired: dict[Direction, Signal]
    ) -> str:
        if self.behavior is ControllerBehavior.AUTO:
            return "APPLIED"
        if self.behavior is ControllerBehavior.NACK:
            return "NACK"
        if self.behavior is ControllerBehavior.OFFLINE:
            return "OFFLINE"
        # DELAYED: apply later, outside this call, so no request handler
        # ever blocks waiting for hardware.
        asyncio.create_task(self._delayed_apply(junction_id))
        return "DELAYED"

    async def _delayed_apply(self, junction_id: str) -> None:
        await asyncio.sleep(max(0, self.delay_ms) / 1000.0)
        if self.on_applied is not None:
            await self.on_applied(junction_id)
