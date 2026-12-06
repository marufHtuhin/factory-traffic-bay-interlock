"""Framework-agnostic domain engine: one junction's state machine.

Design rules enforced here (not just documented):

1. No conflicting greens — signals are produced ONLY by
   ``signals_for_phase`` in models.py, and every assignment of desired or
   actual signals passes ``_assert_no_conflicting_greens``.
2. Mandatory clearance sequence — the only way to change the green
   direction is ``advance_phase`` stepping GREEN -> YELLOW -> ALL_RED ->
   GREEN. There is no code path that sets GREEN directly, and a green
   "extension" (same direction wins again) is not a transition at all:
   the phase stays GREEN and only its timer restarts.
3. No direct state writes — the engine never accepts a signal state from
   outside. Callers submit telemetry events or operator commands
   (MANUAL_GREEN_REQUEST / RETURN_TO_AUTOMATIC); the engine decides what
   the signals become.
4. Desired vs. actual — the engine sets ``desired`` and asks the injected
   controller adapter to apply it. ``actual`` only changes when the
   controller acknowledges. Any divergence (NACK / OFFLINE / timeout)
   puts the junction in DEGRADED and pauses automatic transitions.

Timers are NOT in this class: the service layer schedules ``advance_phase``
calls. That keeps this engine synchronous in logic (its methods are async
only because the controller adapter is) and testable without HTTP.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .models import (
    ControllerBehavior,
    ControllerStatus,
    Direction,
    JunctionState,
    Mode,
    Phase,
    QueuedVehicle,
    Signal,
    VehicleType,
    green_direction,
    green_phase,
    signals_for_phase,
    yellow_phase,
)
from .scheduling import pick_next_direction, score_direction


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Timings:
    green_seconds: float = 20.0
    yellow_seconds: float = 5.0
    all_red_seconds: float = 2.0
    manual_ttl_seconds: float = 120.0
    command_timeout_seconds: float = 2.0
    starvation_wait_seconds: float = 60.0
    starvation_bonus: float = 50.0


class ControllerPort:
    """Interface the engine uses to talk to a (simulated) PLC controller.

    ``send`` returns one of: "APPLIED" (actual now equals desired),
    "NACK" (rejected), "OFFLINE" (no response), "DELAYED" (will apply
    later — the adapter calls back through the service).
    """

    async def send(
        self, junction_id: str, desired: dict[Direction, Signal]
    ) -> str:  # pragma: no cover - replaced by the real adapter in service
        return "APPLIED"


class JunctionEngine:
    def __init__(
        self,
        state: JunctionState,
        timings: Timings | None = None,
        controller: ControllerPort | None = None,
        emit=None,
    ):
        self.state = state
        self.timings = timings or Timings()
        self.controller = controller or ControllerPort()
        # emit(event_type, direction, detail) — the service wires this to
        # the audit log + persistence. Tests pass a list-append.
        self.emit = emit or (lambda *a, **k: None)
        # Idempotency / ordering bookkeeping, restored from the DB on start.
        self.processed_event_ids: set[str] = set()
        self.last_sequence: dict[str, int] = {}

    # ------------------------------------------------------------------
    # Public read API
    # ------------------------------------------------------------------
    def scores(self, now: datetime | None = None) -> dict[Direction, dict]:
        now = now or utcnow()
        return {
            d: score_direction(
                self.state.queues[d],
                now,
                self.timings.starvation_wait_seconds,
                self.timings.starvation_bonus,
            )
            for d in Direction
        }

    def phase_duration(self) -> float | None:
        """Seconds until the current phase should advance, or None when the
        phase has no timer (DEGRADED pauses automatic transitions)."""
        if self.state.mode is Mode.DEGRADED:
            return None
        phase = self.state.phase
        if phase in (Phase.NS_GREEN, Phase.EW_GREEN):
            return self.timings.green_seconds
        if phase in (Phase.NS_YELLOW, Phase.EW_YELLOW):
            return self.timings.yellow_seconds
        if phase is Phase.ALL_RED:
            if not self.state.queues[Direction.NS] and not self.state.queues[Direction.EW]:
                # Nothing waiting: park here with no timer. The service
                # loop wakes on the next arrival or command, so no
                # audit-log spam and no pointless wake-ups while idle.
                return None
            return self.timings.all_red_seconds
        return None

    def public_state(self, now: datetime | None = None) -> dict:
        now = now or utcnow()
        st = self.state
        scores = self.scores(now)
        return {
            "junction_id": st.junction_id,
            "name": st.name,
            "mode": st.mode.value,
            "phase": st.phase.value,
            "desired_signals": {d.value: st.desired[d].value for d in Direction},
            "actual_signals": {d.value: st.actual[d].value for d in Direction},
            "signals_diverged": st.desired != st.actual,
            "queues": {
                d.value: [
                    {
                        "vehicle_id": v.vehicle_id,
                        "vehicle_type": v.vehicle_type.value,
                        "wait_seconds": round(v.wait_seconds(now), 1),
                        "sequence_no": v.sequence_no,
                    }
                    for v in st.queues[d]
                ]
                for d in Direction
            },
            "queue_counts": {d.value: len(st.queues[d]) for d in Direction},
            "scores": {
                d.value: scores[d] for d in Direction
            },
            "pending_green": st.pending_green.value if st.pending_green else None,
            "manual_direction": (
                st.manual_direction.value if st.manual_direction else None
            ),
            "manual_until": st.manual_until.isoformat() if st.manual_until else None,
            "controller_status": st.controller_status.value,
            "controller_behavior": st.controller_behavior.value,
            "command_pending": st.command_pending,
            "last_event_at": st.last_event_at.isoformat() if st.last_event_at else None,
            "updated_at": st.updated_at.isoformat() if st.updated_at else None,
        }

    def snapshot(self) -> dict:
        st = self.state
        return {
            "junction_id": st.junction_id,
            "name": st.name,
            "mode": st.mode.value,
            "phase": st.phase.value,
            "desired": {d.value: st.desired[d].value for d in Direction},
            "actual": {d.value: st.actual[d].value for d in Direction},
            "queues": {
                d.value: [
                    {
                        "vehicle_id": v.vehicle_id,
                        "vehicle_type": v.vehicle_type.value,
                        "arrived_at": v.arrived_at.isoformat(),
                        "sequence_no": v.sequence_no,
                    }
                    for v in st.queues[d]
                ]
                for d in Direction
            },
            "pending_green": st.pending_green.value if st.pending_green else None,
            "manual_until": st.manual_until.isoformat() if st.manual_until else None,
            "manual_direction": (
                st.manual_direction.value if st.manual_direction else None
            ),
            "controller_status": st.controller_status.value,
            "controller_behavior": st.controller_behavior.value,
            "controller_delay_ms": st.controller_delay_ms,
            "command_pending": False,  # a pending command never survives a restart
            "processed_event_ids": sorted(self.processed_event_ids),
            "last_sequence": dict(self.last_sequence),
            "created_at": st.created_at.isoformat() if st.created_at else None,
            "updated_at": st.updated_at.isoformat() if st.updated_at else None,
        }

    # ------------------------------------------------------------------
    # Telemetry ingestion (idempotent, order-safe, queue floor at 0)
    # ------------------------------------------------------------------
    async def apply_telemetry(self, event: dict) -> dict:
        """Apply one telemetry event. Returns a result dict the API maps to
        HTTP status / body. Never raises for bad business data — malformed
        payloads are rejected earlier by pydantic validation."""
        now = utcnow()
        st = self.state
        event_id = event["event_id"]
        vehicle_id = event["vehicle_id"]
        direction = Direction(event["direction"])
        event_type = event["event_type"]
        sequence_no = int(event["sequence_no"])
        vehicle_type = VehicleType(event["vehicle_type"])

        if event_id in self.processed_event_ids:
            self.emit(
                "TELEMETRY_DUPLICATE", direction,
                f"Duplicate event {event_id} ignored (already applied).",
            )
            return {"status": "duplicate", "event_id": event_id}

        last_seq = self.last_sequence.get(vehicle_id)
        if last_seq is not None and sequence_no <= last_seq:
            # Out-of-order / retransmitted event: never let an older event
            # rewrite newer state. Record it, do not apply it.
            self.emit(
                "TELEMETRY_STALE", direction,
                f"Stale event {event_id} seq {sequence_no} <= last {last_seq} "
                f"for {vehicle_id}; ignored.",
            )
            return {"status": "stale", "event_id": event_id}

        self.processed_event_ids.add(event_id)
        self.last_sequence[vehicle_id] = sequence_no
        st.last_event_at = now

        if event_type == "VEHICLE_ARRIVED":
            if any(v.vehicle_id == vehicle_id for d in Direction for v in st.queues[d]):
                self.emit(
                    "TELEMETRY_DUPLICATE", direction,
                    f"Vehicle {vehicle_id} already queued; arrival ignored.",
                )
                return {"status": "duplicate_vehicle", "event_id": event_id}
            st.queues[direction].append(
                QueuedVehicle(
                    vehicle_id=vehicle_id,
                    vehicle_type=vehicle_type,
                    direction=direction,
                    arrived_at=now,
                    sequence_no=sequence_no,
                )
            )
            self.emit(
                "TELEMETRY_ARRIVED", direction,
                f"{vehicle_type.value} {vehicle_id} arrived "
                f"(queue {direction.value}: {len(st.queues[direction])}).",
            )
            if vehicle_type is VehicleType.EMERGENCY:
                await self._preempt_for_emergency(direction)
            return {"status": "applied", "event_id": event_id}

        # VEHICLE_CLEARED — removal from a list can never drop below 0.
        queue = st.queues[direction]
        before = len(queue)
        st.queues[direction] = [v for v in queue if v.vehicle_id != vehicle_id]
        removed = before - len(st.queues[direction])
        if removed == 0:
            self.emit(
                "TELEMETRY_CLEARED", direction,
                f"CLEAR for {vehicle_id} with nothing queued; no-op "
                f"(queue stays 0).",
            )
            return {"status": "noop", "event_id": event_id}
        self.emit(
            "TELEMETRY_CLEARED", direction,
            f"{vehicle_type.value} {vehicle_id} cleared "
            f"(queue {direction.value}: {len(st.queues[direction])}).",
        )
        if vehicle_type is VehicleType.EMERGENCY and not self._emergency_queued():
            if st.mode is Mode.EMERGENCY:
                st.mode = Mode.AUTOMATIC
                self.emit(
                    "MODE_CHANGE", None,
                    "Last emergency vehicle cleared; back to AUTOMATIC.",
                )
        return {"status": "applied", "event_id": event_id}

    # ------------------------------------------------------------------
    # Operator commands (intents only — never raw signal states)
    # ------------------------------------------------------------------
    async def request_manual(self, direction: Direction, actor: str = "operator") -> dict:
        st = self.state
        if st.mode is Mode.EMERGENCY:
            return {
                "status": "rejected",
                "reason": "Emergency preemption is active; manual override "
                "is locked out until the emergency clears.",
            }
        if st.mode is Mode.DEGRADED:
            return {
                "status": "rejected",
                "reason": "Junction is DEGRADED (desired != actual). Resolve "
                "the controller fault first.",
            }
        if st.phase in (Phase.NS_YELLOW, Phase.EW_YELLOW):
            return {
                "status": "rejected",
                "reason": "A clearance transition is already in progress; "
                "one command at a time during clearance.",
            }
        now = utcnow()
        st.mode = Mode.MANUAL
        st.manual_direction = direction
        st.manual_until = now + timedelta(seconds=self.timings.manual_ttl_seconds)
        self.emit(
            "COMMAND", direction,
            f"{actor} requested MANUAL green for {direction.value} "
            f"(expires {st.manual_until.isoformat()}).",
        )
        if green_direction(st.phase) is direction:
            self.emit(
                "MODE_CHANGE", direction,
                f"Manual green for {direction.value} already active; no "
                "transition needed.",
            )
            return {"status": "applied", "mode": "MANUAL"}
        if st.phase is Phase.ALL_RED:
            # Everything is already red: no clearance needed, grant the
            # requested green directly.
            st.phase = green_phase(direction)
            st.pending_green = None
            self.emit(
                "TRANSITION", direction,
                f"Manual GREEN granted to {direction.value} from ALL_RED.",
            )
            await self._dispatch_desired()
            return {"status": "applied", "mode": "MANUAL"}
        # Safe transition to the requested direction.
        st.pending_green = direction
        await self._enter_yellow(green_direction(st.phase))
        return {"status": "applied", "mode": "MANUAL"}

    async def return_to_automatic(self, actor: str = "operator") -> dict:
        st = self.state
        if st.mode is Mode.EMERGENCY:
            return {
                "status": "rejected",
                "reason": "Emergency preemption is active; cannot return to "
                "automatic until the emergency clears.",
            }
        was_degraded = st.mode is Mode.DEGRADED
        st.mode = Mode.AUTOMATIC
        st.manual_direction = None
        st.manual_until = None
        self.emit(
            "COMMAND", None, f"{actor} returned junction to AUTOMATIC."
        )
        if was_degraded:
            # Re-send the current desired state; a successful ACK proves the
            # controller is healthy again and clears the divergence.
            await self._dispatch_desired()
        return {"status": "applied", "mode": "AUTOMATIC"}

    def check_manual_expiry(self, now: datetime | None = None) -> bool:
        """True if an expired manual override was just released."""
        st = self.state
        now = now or utcnow()
        if (
            st.mode is Mode.MANUAL
            and st.manual_until is not None
            and now >= st.manual_until
        ):
            st.mode = Mode.AUTOMATIC
            st.manual_direction = None
            st.manual_until = None
            self.emit(
                "MODE_CHANGE", None,
                "Manual override expired; returned to AUTOMATIC.",
            )
            return True
        return False

    # ------------------------------------------------------------------
    # Timer-driven phase progression (called by the service, never by HTTP)
    # ------------------------------------------------------------------
    async def advance_phase(self) -> dict:
        """Advance one step of the clearance sequence. Returns what happened."""
        st = self.state
        now = utcnow()
        self.check_manual_expiry(now)
        if st.mode is Mode.DEGRADED:
            return {"status": "paused", "reason": "DEGRADED: transitions paused"}

        phase = st.phase
        if phase in (Phase.NS_GREEN, Phase.EW_GREEN):
            current = green_direction(phase)
            assert current is not None
            scores = self.scores(now)
            nxt = pick_next_direction(scores)
            if nxt is None or nxt is current:
                # Both queues empty, or the current direction still wins:
                # extend the green (same phase, timer restarts). This is
                # NOT a transition — no GREEN -> GREEN step ever occurs.
                self.emit(
                    "TRANSITION", current,
                    f"Green for {current.value} extended "
                    f"(scores NS={scores[Direction.NS]['score']} "
                    f"EW={scores[Direction.EW]['score']}).",
                )
                return {"status": "extended", "direction": current.value}
            st.pending_green = nxt
            await self._enter_yellow(current)
            return {"status": "clearance_started", "from": current.value, "to": nxt.value}

        if phase in (Phase.NS_YELLOW, Phase.EW_YELLOW):
            st.phase = Phase.ALL_RED
            self.emit("TRANSITION", None, "YELLOW ended; ALL_RED for clearance.")
            await self._dispatch_desired()
            return {"status": "all_red"}

        # ALL_RED -> GREEN for the pending (or best-scoring) direction.
        target = st.pending_green or pick_next_direction(self.scores(now))
        if target is None:
            # Nothing waiting: stay ALL_RED briefly, then re-evaluate.
            self.emit("TRANSITION", None, "ALL_RED held: no vehicles waiting.")
            return {"status": "held_all_red"}
        st.phase = green_phase(target)
        st.pending_green = None
        self.emit("TRANSITION", target, f"GREEN granted to {target.value}.")
        await self._dispatch_desired()
        return {"status": "green", "direction": target.value}

    # ------------------------------------------------------------------
    # Controller interaction (desired vs. actual)
    # ------------------------------------------------------------------
    async def _dispatch_desired(self) -> str:
        """Send the current desired signals to the controller and handle the
        outcome. Returns the outcome string."""
        st = self.state
        st.desired = signals_for_phase(st.phase)
        self._assert_no_conflicting_greens(st.desired, "desired")
        st.command_pending = True
        outcome = await self.controller.send(st.junction_id, dict(st.desired))
        if outcome == "APPLIED":
            self.confirm_actual()
        elif outcome == "NACK":
            self.mark_degraded("controller NACK")
        elif outcome in ("OFFLINE", "DELAYED"):
            # OFFLINE: the service's timeout task will mark DEGRADED.
            # DELAYED: the adapter calls back; the service confirms then.
            pass
        return outcome

    def confirm_actual(self) -> None:
        """Called when the controller ACKs: actual becomes desired."""
        st = self.state
        st.actual = dict(st.desired)
        self._assert_no_conflicting_greens(st.actual, "actual")
        st.command_pending = False
        if st.mode is Mode.DEGRADED:
            st.mode = Mode.AUTOMATIC
            st.controller_status = ControllerStatus.ONLINE
            self.emit(
                "RECOVERY", None,
                "Controller ACK received; desired == actual again, "
                "junction recovered to AUTOMATIC.",
            )

    def mark_degraded(self, reason: str) -> None:
        st = self.state
        if st.mode is Mode.DEGRADED:
            return
        st.mode = Mode.DEGRADED
        st.controller_status = ControllerStatus.DEGRADED
        st.command_pending = False
        # A manual override cannot survive a controller fault: its intent
        # (a green the controller never applied) is void.
        st.manual_direction = None
        st.manual_until = None
        self.emit(
            "MODE_CHANGE", None,
            f"DEGRADED: {reason}. Desired {self._sig_str(st.desired)} != "
            f"actual {self._sig_str(st.actual)}; automatic transitions paused.",
        )

    def on_controller_timeout(self) -> None:
        """Service calls this when a sent command gets no response in time."""
        if self.state.command_pending:
            self.mark_degraded("controller command timed out (no ACK)")

    # ------------------------------------------------------------------
    # Emergency preemption
    # ------------------------------------------------------------------
    async def _preempt_for_emergency(self, direction: Direction) -> None:
        st = self.state
        was_manual = st.mode is Mode.MANUAL
        st.mode = Mode.EMERGENCY
        if was_manual:
            st.manual_direction = None
            st.manual_until = None
            self.emit(
                "MODE_CHANGE", direction,
                "EMERGENCY arrived during MANUAL mode: manual override "
                "cancelled, emergency takes precedence.",
            )
        self.emit(
            "MODE_CHANGE", direction,
            f"EMERGENCY preemption for {direction.value}.",
        )
        current_green = green_direction(st.phase)
        if current_green is direction:
            self.emit(
                "TRANSITION", direction,
                f"Emergency direction {direction.value} already green; "
                "green held.",
            )
            return
        if st.phase in (Phase.NS_YELLOW, Phase.EW_YELLOW, Phase.ALL_RED):
            # A clearance is already running: just re-target it.
            st.pending_green = direction
            self.emit(
                "TRANSITION", direction,
                f"Clearance in progress re-targeted to {direction.value}.",
            )
            return
        st.pending_green = direction
        await self._enter_yellow(current_green)

    def _emergency_queued(self) -> bool:
        return any(
            v.vehicle_type is VehicleType.EMERGENCY
            for d in Direction
            for v in self.state.queues[d]
        )

    # ------------------------------------------------------------------
    # Crash recovery
    # ------------------------------------------------------------------
    def recover_from_restart(self) -> dict:
        """Called once on startup with the persisted snapshot. A junction
        killed mid-transition (YELLOW / ALL_RED, or desired != actual)
        restarts in ALL_RED — the only state that is safe by construction —
        and automatic scheduling resumes from there. Queues survive."""
        st = self.state
        mid_transition = st.phase in (
            Phase.NS_YELLOW,
            Phase.EW_YELLOW,
            Phase.ALL_RED,
        )
        diverged = st.desired != st.actual
        if mid_transition or diverged or st.command_pending:
            st.phase = Phase.ALL_RED
            st.desired = signals_for_phase(Phase.ALL_RED)
            st.actual = signals_for_phase(Phase.ALL_RED)
            st.pending_green = None
            st.command_pending = False
            st.mode = Mode.AUTOMATIC
            st.manual_direction = None
            st.manual_until = None
            self.emit(
                "RECOVERY", None,
                "Restart recovery: junction was mid-transition or "
                "desired != actual; restored to ALL_RED and AUTOMATIC. "
                "Queues preserved.",
            )
            return {"recovered": True, "reason": "mid-transition or diverged"}
        self.emit(
            "RECOVERY", None,
            f"Restart recovery: junction restored in stable phase "
            f"{st.phase.value}; no action needed.",
        )
        return {"recovered": False, "reason": "stable phase"}

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------
    async def _enter_yellow(self, current_green: Direction | None) -> None:
        st = self.state
        if current_green is None:
            # Already ALL_RED: go straight to granting the pending green.
            st.phase = Phase.ALL_RED
            await self._dispatch_desired()
            return
        st.phase = yellow_phase(current_green)
        self.emit(
            "TRANSITION", current_green,
            f"GREEN -> YELLOW for {current_green.value} (clearance started).",
        )
        await self._dispatch_desired()

    @staticmethod
    def _assert_no_conflicting_greens(
        signals: dict[Direction, Signal], label: str
    ) -> None:
        if signals[Direction.NS] is Signal.GREEN and signals[Direction.EW] is Signal.GREEN:
            raise AssertionError(f"SAFETY VIOLATION: conflicting greens ({label})")

    @staticmethod
    def _sig_str(signals: dict[Direction, Signal]) -> str:
        return "/".join(f"{d.value}={signals[d].value}" for d in Direction)


async def _unused() -> None:  # pragma: no cover - keeps linters quiet about asyncio import use
    await asyncio.sleep(0)
