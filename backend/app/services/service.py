"""Service layer: owns engines, per-junction locks, timers and recovery.

Responsibilities (and only these — the domain engine owns the rules):

* Load persisted junctions on startup, run crash recovery, seed
  "Junction A" when the database is empty.
* Serialise every mutation of a junction behind that junction's
  asyncio.Lock (the concurrency strategy: one lock per junction, so
  events arriving milliseconds apart are applied strictly in order and
  can never corrupt the state machine).
* Run the phase timers as background asyncio tasks — never a sleep inside
  a request handler. A timer only ever calls ``engine.advance_phase``.
* Persist every state change (the engine's ``emit`` hook writes the audit
  row and the snapshot) and fire the command-timeout task when a command
  gets no controller response.
* Expose a plain async API the FastAPI routes call. The service knows
  nothing about HTTP.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone

from ..adapters.controller import SimulatedController
from ..config import (
    ALL_RED_SECONDS,
    COMMAND_TIMEOUT_SECONDS,
    DATABASE_URL,
    GREEN_SECONDS,
    MANUAL_OVERRIDE_TTL_SECONDS,
    STARVATION_BONUS,
    STARVATION_WAIT_SECONDS,
    YELLOW_SECONDS,
)
from ..domain.engine import JunctionEngine, Timings, utcnow
from ..domain.models import (
    ControllerBehavior,
    ControllerStatus,
    Direction,
    JunctionState,
    Mode,
    Phase,
    QueuedVehicle,
    Signal,
    VehicleType,
)
from ..persistence.store import Store


class JunctionNotFound(Exception):
    def __init__(self, junction_id: str):
        super().__init__(f"Junction {junction_id} not found")
        self.junction_id = junction_id


class CommandRejected(Exception):
    """A command the engine refused for a business reason (409)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class JunctionService:
    def __init__(self, database_url: str = DATABASE_URL):
        self.store = Store(database_url)
        self.timings = Timings(
            green_seconds=GREEN_SECONDS,
            yellow_seconds=YELLOW_SECONDS,
            all_red_seconds=ALL_RED_SECONDS,
            manual_ttl_seconds=MANUAL_OVERRIDE_TTL_SECONDS,
            command_timeout_seconds=COMMAND_TIMEOUT_SECONDS,
            starvation_wait_seconds=STARVATION_WAIT_SECONDS,
            starvation_bonus=STARVATION_BONUS,
        )
        self.engines: dict[str, JunctionEngine] = {}
        self.controllers: dict[str, SimulatedController] = {}
        self.locks: dict[str, asyncio.Lock] = {}
        self._wakeup: dict[str, asyncio.Event] = {}
        self._timer_tasks: list[asyncio.Task] = []
        self._started = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def start(self) -> None:
        if self._started:
            return
        self.store.init_db()
        for snap in self.store.load_all_snapshots():
            self._load_engine(snap, recover=True)
        if not self.engines:
            await self.create_junction("Junction A")
        self._started = True
        for jid in list(self.engines):
            self._timer_tasks.append(asyncio.create_task(self._run_junction(jid)))

    async def stop(self) -> None:
        for task in self._timer_tasks:
            task.cancel()
        if self._timer_tasks:
            await asyncio.gather(*self._timer_tasks, return_exceptions=True)
        self._timer_tasks.clear()
        self._started = False

    # ------------------------------------------------------------------
    # Junction management
    # ------------------------------------------------------------------
    def _load_engine(self, snap: dict, recover: bool) -> JunctionEngine:
        jid = snap["junction_id"]
        state = JunctionState(
            junction_id=jid,
            name=snap["name"],
            mode=Mode(snap["mode"]),
            phase=Phase(snap["phase"]),
            desired={Direction(k): Signal(v) for k, v in snap["desired"].items()},
            actual={Direction(k): Signal(v) for k, v in snap["actual"].items()},
            queues={
                Direction(d): [
                    QueuedVehicle(
                        vehicle_id=v["vehicle_id"],
                        vehicle_type=VehicleType(v["vehicle_type"]),
                        direction=Direction(d),
                        arrived_at=datetime.fromisoformat(v["arrived_at"]),
                        sequence_no=v["sequence_no"],
                    )
                    for v in vs
                ]
                for d, vs in snap["queues"].items()
            },
            pending_green=Direction(snap["pending_green"]) if snap["pending_green"] else None,
            manual_until=(
                datetime.fromisoformat(snap["manual_until"])
                if snap["manual_until"]
                else None
            ),
            manual_direction=(
                Direction(snap["manual_direction"]) if snap["manual_direction"] else None
            ),
            controller_status=ControllerStatus(snap["controller_status"]),
            controller_behavior=ControllerBehavior(snap["controller_behavior"]),
            controller_delay_ms=snap["controller_delay_ms"],
            created_at=(
                datetime.fromisoformat(snap["created_at"]) if snap["created_at"] else None
            ),
            updated_at=(
                datetime.fromisoformat(snap["updated_at"]) if snap["updated_at"] else None
            ),
        )
        controller = SimulatedController(state.controller_behavior, state.controller_delay_ms)
        controller.on_applied = self._on_controller_applied
        engine = JunctionEngine(state, self.timings, controller)
        engine.emit = self._make_emit(jid)
        ids, last_seq = self.store.load_processed(jid)
        engine.processed_event_ids = ids
        engine.last_sequence = last_seq
        self.engines[jid] = engine
        self.controllers[jid] = controller
        self.locks[jid] = asyncio.Lock()
        self._wakeup[jid] = asyncio.Event()
        if recover:
            engine.recover_from_restart()
        return engine

    def _make_emit(self, junction_id: str):
        def emit(event_type: str, direction, detail: str) -> None:
            engine = self.engines[junction_id]
            self.store.append_audit(
                junction_id,
                event_type,
                direction.value if isinstance(direction, Direction) else None,
                engine.state.mode.value,
                detail,
            )
            engine.state.updated_at = utcnow()
            self.store.save_snapshot(engine.snapshot())

        return emit

    async def create_junction(self, name: str) -> dict:
        jid = f"j-{uuid.uuid4().hex[:8]}"
        now = utcnow()
        state = JunctionState(
            junction_id=jid,
            name=name,
            mode=Mode.AUTOMATIC,
            phase=Phase.ALL_RED,
            created_at=now,
            updated_at=now,
        )
        snap_engine = JunctionEngine(state, self.timings)
        snap = snap_engine.snapshot()
        self.store.save_snapshot(snap)
        self.store.append_audit(
            jid, "JUNCTION_CREATED", None, Mode.AUTOMATIC.value,
            f"Junction '{name}' created (starts ALL_RED, AUTOMATIC).",
        )
        engine = self._load_engine(snap, recover=False)
        if self._started:
            self._timer_tasks.append(asyncio.create_task(self._run_junction(jid)))
        return engine.public_state()

    def list_junctions(self) -> list[dict]:
        return [e.public_state() for e in self.engines.values()]

    def get_state(self, junction_id: str) -> dict:
        return self._engine(junction_id).public_state()

    def _engine(self, junction_id: str) -> JunctionEngine:
        engine = self.engines.get(junction_id)
        if engine is None:
            raise JunctionNotFound(junction_id)
        return engine

    def _wake(self, junction_id: str) -> None:
        event = self._wakeup.get(junction_id)
        if event is not None:
            event.set()

    # ------------------------------------------------------------------
    # Telemetry
    # ------------------------------------------------------------------
    async def apply_telemetry(self, event: dict) -> dict:
        junction_id = event.get("junction_id") or self._default_junction_id()
        engine = self._engine(junction_id)
        async with self.locks[junction_id]:
            result = await engine.apply_telemetry(event)
            if result["status"] == "applied":
                self.store.record_processed_event(
                    event["event_id"], junction_id, event["vehicle_id"],
                    int(event["sequence_no"]), "applied",
                )
            self._after_dispatch(junction_id)
            self._wake(junction_id)
            return {**result, "junction_id": junction_id, "state": engine.public_state()}

    def _default_junction_id(self) -> str:
        # The spec's event schema carries no junction; the default is
        # Junction A when it exists, otherwise the first junction.
        # Documented as an assumption in the README.
        for jid, engine in self.engines.items():
            if engine.state.name == "Junction A":
                return jid
        return next(iter(self.engines))

    # ------------------------------------------------------------------
    # Operator commands
    # ------------------------------------------------------------------
    async def command(self, junction_id: str, command: str, direction: str | None, actor: str = "operator") -> dict:
        engine = self._engine(junction_id)
        async with self.locks[junction_id]:
            if command == "MANUAL_GREEN_REQUEST":
                if direction is None:
                    raise CommandRejected("MANUAL_GREEN_REQUEST requires a direction (NS or EW).")
                result = await engine.request_manual(Direction(direction), actor)
            elif command == "RETURN_TO_AUTOMATIC":
                result = await engine.return_to_automatic(actor)
            else:  # pragma: no cover - pydantic rejects unknown commands first
                raise CommandRejected(f"Unknown command {command}.")
            if result["status"] == "rejected":
                raise CommandRejected(result["reason"])
            self._after_dispatch(junction_id)
            self._wake(junction_id)
            return {**result, "junction_id": junction_id, "state": engine.public_state()}

    # ------------------------------------------------------------------
    # Controller simulation
    # ------------------------------------------------------------------
    async def set_controller_behavior(
        self, junction_id: str, behavior: str, delay_ms: int = 0
    ) -> dict:
        engine = self._engine(junction_id)
        async with self.locks[junction_id]:
            behavior_enum = ControllerBehavior(behavior)
            engine.state.controller_behavior = behavior_enum
            engine.state.controller_delay_ms = delay_ms
            self.controllers[junction_id].behavior = behavior_enum
            self.controllers[junction_id].delay_ms = delay_ms
            engine.emit(
                "CONTROLLER", None,
                f"Controller behaviour set to {behavior_enum.value}"
                + (f" (delay {delay_ms} ms)" if behavior_enum is ControllerBehavior.DELAYED else "")
                + ".",
            )
            if behavior_enum is ControllerBehavior.AUTO and engine.state.command_pending:
                # Operator fixed the controller: re-send the desired state so
                # an ACK can clear a DEGRADED divergence.
                await engine._dispatch_desired()
                self._after_dispatch(junction_id)
            self._wake(junction_id)
            return {"junction_id": junction_id, "state": engine.public_state()}

    async def _on_controller_applied(self, junction_id: str) -> None:
        """Delayed-ACK callback from the simulated controller."""
        engine = self.engines.get(junction_id)
        if engine is None:
            return
        async with self.locks[junction_id]:
            if engine.state.command_pending:
                engine.confirm_actual()
            self._wake(junction_id)

    # ------------------------------------------------------------------
    # History
    # ------------------------------------------------------------------
    def history(
        self,
        junction_id: str,
        event_type: str | None = None,
        direction: str | None = None,
        mode: str | None = None,
        limit: int = 200,
    ) -> list[dict]:
        self._engine(junction_id)  # raises 404 for unknown junctions
        return self.store.history(junction_id, event_type, direction, mode, limit)

    # ------------------------------------------------------------------
    # Timers (background tasks only — never inside request handlers)
    # ------------------------------------------------------------------
    def _after_dispatch(self, junction_id: str) -> None:
        """After any dispatch, arm the command timeout when a response is
        still outstanding (OFFLINE or DELAYED controller)."""
        engine = self.engines[junction_id]
        if engine.state.command_pending:
            asyncio.create_task(self._command_timeout(junction_id))

    async def _command_timeout(self, junction_id: str) -> None:
        await asyncio.sleep(self.timings.command_timeout_seconds)
        engine = self.engines.get(junction_id)
        if engine is None:
            return
        async with self.locks[junction_id]:
            engine.on_controller_timeout()

    async def _run_junction(self, junction_id: str) -> None:
        """One background task per junction: sleep until the current phase
        ends (or until a state change wakes it), then advance one step."""
        while True:
            engine = self.engines.get(junction_id)
            if engine is None:
                return
            duration = engine.phase_duration()
            # In MANUAL mode the override can expire before the phase ends.
            if engine.state.mode is Mode.MANUAL and engine.state.manual_until:
                until_expiry = (engine.state.manual_until - utcnow()).total_seconds()
                if until_expiry <= 0:
                    duration = 0
                elif duration is None or until_expiry < duration:
                    duration = until_expiry
            event = self._wakeup[junction_id]
            if duration is None:
                await event.wait()
                event.clear()
                continue
            try:
                await asyncio.wait_for(event.wait(), timeout=max(0.0, duration))
                event.clear()
                continue  # state changed — recompute the deadline
            except asyncio.TimeoutError:
                pass
            async with self.locks[junction_id]:
                await engine.advance_phase()
                self._after_dispatch(junction_id)
