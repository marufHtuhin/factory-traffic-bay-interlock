"""Domain-engine tests: safety invariants, scheduling, idempotency,
emergency preemption, manual override, controller divergence, recovery.

The engine is exercised directly (no HTTP), with a fake controller and a
collecting emit hook. Async engine methods are driven with asyncio.run()
so no pytest-asyncio plugin is needed.
"""

import asyncio
import random
from datetime import datetime, timedelta, timezone

from app.domain.engine import JunctionEngine, Timings, utcnow
from app.domain.models import (
    ControllerBehavior,
    Direction,
    JunctionState,
    Mode,
    Phase,
    Signal,
    VehicleType,
)
from app.domain.scheduling import pick_next_direction, score_direction


def make_engine(controller_outcome="APPLIED", **timing_overrides):
    timings = Timings(
        green_seconds=0.3,
        yellow_seconds=0.1,
        all_red_seconds=0.1,
        manual_ttl_seconds=5,
        command_timeout_seconds=0.3,
        **timing_overrides,
    )
    events = []

    class FakeController:
        async def send(self, junction_id, desired):
            return controller_outcome

    state = JunctionState(junction_id="j-test", name="Junction A")
    engine = JunctionEngine(
        state, timings, FakeController(), emit=lambda *a: events.append(a)
    )
    return engine, events


def run(coro):
    return asyncio.run(coro)


def event(event_id, vehicle_id, vehicle_type, direction, event_type, seq, ts=None):
    return {
        "event_id": event_id,
        "vehicle_id": vehicle_id,
        "vehicle_type": vehicle_type,
        "direction": direction,
        "event_type": event_type,
        "sequence_no": seq,
        "timestamp": (ts or utcnow()).isoformat(),
    }


def assert_no_conflicting_greens(engine):
    for label, signals in (("desired", engine.state.desired), ("actual", engine.state.actual)):
        assert not (
            signals[Direction.NS] is Signal.GREEN
            and signals[Direction.EW] is Signal.GREEN
        ), f"conflicting greens in {label}"


# ----------------------------------------------------------------------
# Invariant 1: no conflicting greens, ever
# ----------------------------------------------------------------------
def test_no_conflicting_greens_after_random_operations():
    engine, _ = make_engine()
    rng = random.Random(42)
    ops = []
    for i in range(60):
        kind = rng.choice(["arrive", "clear", "manual", "advance", "auto"])
        direction = rng.choice(["NS", "EW"])
        vtype = rng.choice(["TRUCK", "FORKLIFT", "EMPLOYEE_VEHICLE", "EMERGENCY"])
        ops.append((kind, direction, vtype, i))
    for kind, direction, vtype, i in ops:
        if kind == "arrive":
            run(engine.apply_telemetry(event(f"e{i}", f"v{i}", vtype, direction, "VEHICLE_ARRIVED", i)))
        elif kind == "clear":
            run(engine.apply_telemetry(event(f"e{i}", f"v{i}", vtype, direction, "VEHICLE_CLEARED", i)))
        elif kind == "manual":
            run(engine.request_manual(Direction(direction)))
        elif kind == "advance":
            run(engine.advance_phase())
        else:
            run(engine.return_to_automatic())
        assert_no_conflicting_greens(engine)


# ----------------------------------------------------------------------
# Invariant 2: mandatory clearance sequence, no direct GREEN -> GREEN
# ----------------------------------------------------------------------
def test_clearance_sequence_enforced():
    engine, _ = make_engine()
    # Start from NS green with an EW truck waiting.
    engine.state.phase = Phase.NS_GREEN
    engine.state.desired = {Direction.NS: Signal.GREEN, Direction.EW: Signal.RED}
    engine.state.actual = dict(engine.state.desired)
    run(engine.apply_telemetry(event("e1", "t1", "TRUCK", "EW", "VEHICLE_ARRIVED", 1)))
    assert run(engine.advance_phase())["status"] == "clearance_started"
    assert engine.state.phase is Phase.NS_YELLOW
    assert run(engine.advance_phase())["status"] == "all_red"
    assert engine.state.phase is Phase.ALL_RED
    result = run(engine.advance_phase())
    assert result == {"status": "green", "direction": "EW"}
    assert engine.state.phase is Phase.EW_GREEN
    assert_no_conflicting_greens(engine)


def test_green_extension_is_not_a_transition():
    engine, _ = make_engine()
    engine.state.phase = Phase.NS_GREEN
    engine.state.desired = {Direction.NS: Signal.GREEN, Direction.EW: Signal.RED}
    engine.state.actual = dict(engine.state.desired)
    result = run(engine.advance_phase())  # both queues empty
    assert result["status"] == "extended"
    assert engine.state.phase is Phase.NS_GREEN  # same phase, timer restarts


# ----------------------------------------------------------------------
# Scheduling formula
# ----------------------------------------------------------------------
def test_scoring_formula_numbers():
    now = datetime.now(timezone.utc)
    from app.domain.models import QueuedVehicle

    queue = [
        QueuedVehicle("t1", VehicleType.TRUCK, Direction.NS, now - timedelta(seconds=10), 1),
        QueuedVehicle("t2", VehicleType.TRUCK, Direction.NS, now - timedelta(seconds=10), 2),
    ]
    # 2 vehicles * 10 + max priority 30 + 10s * 0.5 = 55.0
    assert score_direction(queue, now)["score"] == 55.0
    old_queue = [
        QueuedVehicle("f1", VehicleType.FORKLIFT, Direction.EW, now - timedelta(seconds=70), 1),
    ]
    # 1 * 10 + 20 + 70 * 0.5 + 50 starvation = 115.0
    assert score_direction(old_queue, now)["score"] == 115.0
    assert score_direction([], now)["score"] == 0.0


def test_pick_next_direction_tie_break_is_deterministic():
    now = datetime.now(timezone.utc)
    scores = {
        Direction.NS: {"score": 10.0, "longest_wait_seconds": 5.0},
        Direction.EW: {"score": 10.0, "longest_wait_seconds": 5.0},
    }
    assert pick_next_direction(scores) is Direction.NS
    assert pick_next_direction(
        {Direction.NS: {"score": 0.0, "longest_wait_seconds": 0.0},
         Direction.EW: {"score": 0.0, "longest_wait_seconds": 0.0}}
    ) is None


# ----------------------------------------------------------------------
# Telemetry: idempotency, ordering, queue floor
# ----------------------------------------------------------------------
def test_duplicate_event_id_is_ignored():
    engine, _ = make_engine()
    ev = event("e1", "t1", "TRUCK", "NS", "VEHICLE_ARRIVED", 1)
    assert run(engine.apply_telemetry(ev))["status"] == "applied"
    assert run(engine.apply_telemetry(ev))["status"] == "duplicate"
    assert len(engine.state.queues[Direction.NS]) == 1


def test_out_of_order_sequence_is_ignored():
    engine, _ = make_engine()
    run(engine.apply_telemetry(event("e1", "t1", "TRUCK", "NS", "VEHICLE_ARRIVED", 5)))
    result = run(engine.apply_telemetry(event("e2", "t1", "TRUCK", "NS", "VEHICLE_ARRIVED", 3)))
    assert result["status"] == "stale"
    assert len(engine.state.queues[Direction.NS]) == 1


def test_queue_never_drops_below_zero():
    engine, _ = make_engine()
    result = run(engine.apply_telemetry(event("e1", "ghost", "TRUCK", "NS", "VEHICLE_CLEARED", 1)))
    assert result["status"] == "noop"
    assert len(engine.state.queues[Direction.NS]) == 0


def test_malformed_vehicle_type_rejected_by_domain():
    engine, _ = make_engine()
    try:
        run(engine.apply_telemetry(event("e1", "t1", "SPACESHIP", "NS", "VEHICLE_ARRIVED", 1)))
    except ValueError:
        return
    raise AssertionError("unknown vehicle type should raise ValueError")


# ----------------------------------------------------------------------
# Emergency preemption
# ----------------------------------------------------------------------
def test_emergency_preempts_to_its_direction():
    engine, _ = make_engine()
    engine.state.phase = Phase.NS_GREEN
    engine.state.desired = {Direction.NS: Signal.GREEN, Direction.EW: Signal.RED}
    engine.state.actual = dict(engine.state.desired)
    run(engine.apply_telemetry(event("e1", "amb1", "EMERGENCY", "EW", "VEHICLE_ARRIVED", 1)))
    assert engine.state.mode is Mode.EMERGENCY
    assert engine.state.pending_green is Direction.EW
    assert engine.state.phase is Phase.NS_YELLOW  # clearance started
    run(engine.advance_phase())
    assert engine.state.phase is Phase.ALL_RED
    run(engine.advance_phase())
    assert engine.state.phase is Phase.EW_GREEN
    # Clearing the emergency returns the junction to AUTOMATIC.
    run(engine.apply_telemetry(event("e2", "amb1", "EMERGENCY", "EW", "VEHICLE_CLEARED", 2)))
    assert engine.state.mode is Mode.AUTOMATIC


def test_emergency_during_manual_cancels_manual():
    engine, _ = make_engine()
    engine.state.phase = Phase.NS_GREEN
    engine.state.desired = {Direction.NS: Signal.GREEN, Direction.EW: Signal.RED}
    engine.state.actual = dict(engine.state.desired)
    run(engine.request_manual(Direction.NS))
    assert engine.state.mode is Mode.MANUAL
    run(engine.apply_telemetry(event("e1", "amb1", "EMERGENCY", "EW", "VEHICLE_ARRIVED", 1)))
    assert engine.state.mode is Mode.EMERGENCY
    assert engine.state.manual_until is None


# ----------------------------------------------------------------------
# Manual override
# ----------------------------------------------------------------------
def test_manual_override_from_all_red_grants_directly():
    engine, _ = make_engine()
    assert engine.state.phase is Phase.ALL_RED
    result = run(engine.request_manual(Direction.EW))
    assert result["status"] == "applied"
    assert engine.state.mode is Mode.MANUAL
    assert engine.state.phase is Phase.EW_GREEN
    assert engine.state.actual[Direction.EW] is Signal.GREEN


def test_manual_override_rejected_during_emergency():
    engine, _ = make_engine()
    engine.state.phase = Phase.NS_GREEN
    engine.state.desired = {Direction.NS: Signal.GREEN, Direction.EW: Signal.RED}
    engine.state.actual = dict(engine.state.desired)
    run(engine.apply_telemetry(event("e1", "amb1", "EMERGENCY", "NS", "VEHICLE_ARRIVED", 1)))
    result = run(engine.request_manual(Direction.EW))
    assert result["status"] == "rejected"


def test_manual_override_expires():
    engine, _ = make_engine()
    run(engine.request_manual(Direction.NS))
    assert engine.state.mode is Mode.MANUAL
    engine.state.manual_until = utcnow() - timedelta(seconds=1)
    assert engine.check_manual_expiry() is True
    assert engine.state.mode is Mode.AUTOMATIC
    assert engine.state.manual_direction is None


def test_manual_rejected_while_clearance_in_progress():
    engine, _ = make_engine()
    engine.state.phase = Phase.NS_YELLOW
    result = run(engine.request_manual(Direction.EW))
    assert result["status"] == "rejected"


# ----------------------------------------------------------------------
# Invariant 4: desired vs. actual, DEGRADED on divergence
# ----------------------------------------------------------------------
def test_nack_enters_degraded_and_ack_recovers():
    engine, _ = make_engine(controller_outcome="NACK")
    engine.state.phase = Phase.NS_GREEN
    engine.state.desired = {Direction.NS: Signal.GREEN, Direction.EW: Signal.RED}
    engine.state.actual = dict(engine.state.desired)
    # Force a dispatch: request a manual green for EW.
    run(engine.request_manual(Direction.EW))
    assert engine.state.mode is Mode.DEGRADED
    assert engine.state.desired != engine.state.actual
    assert engine.state.actual[Direction.NS] is Signal.GREEN  # unchanged
    # Operator fixes the controller; the ACK applies the desired state.
    class AppliedController:
        async def send(self, junction_id, desired):
            return "APPLIED"

    engine.controller = AppliedController()
    run(engine.return_to_automatic())
    assert engine.state.mode is Mode.AUTOMATIC
    assert engine.state.desired == engine.state.actual


def test_offline_timeout_enters_degraded():
    engine, _ = make_engine(controller_outcome="OFFLINE")
    engine.state.phase = Phase.ALL_RED
    run(engine.request_manual(Direction.NS))
    assert engine.state.command_pending is True
    assert engine.state.mode is Mode.MANUAL  # not degraded yet — waiting
    engine.on_controller_timeout()
    assert engine.state.mode is Mode.DEGRADED


def test_degraded_pauses_transitions():
    engine, _ = make_engine()
    engine.state.mode = Mode.DEGRADED
    assert engine.phase_duration() is None
    assert run(engine.advance_phase())["status"] == "paused"


# ----------------------------------------------------------------------
# Crash recovery
# ----------------------------------------------------------------------
def test_recovery_from_mid_transition_restores_all_red():
    engine, events = make_engine()
    engine.state.phase = Phase.NS_YELLOW
    engine.state.desired = {Direction.NS: Signal.YELLOW, Direction.EW: Signal.RED}
    engine.state.actual = {Direction.NS: Signal.GREEN, Direction.EW: Signal.RED}
    engine.state.queues[Direction.NS].append(
        __import__("app.domain.models", fromlist=["QueuedVehicle"]).QueuedVehicle(
            "t1", VehicleType.TRUCK, Direction.NS, utcnow(), 1
        )
    )
    result = engine.recover_from_restart()
    assert result["recovered"] is True
    assert engine.state.phase is Phase.ALL_RED
    assert engine.state.mode is Mode.AUTOMATIC
    assert engine.state.desired == engine.state.actual
    assert len(engine.state.queues[Direction.NS]) == 1  # queues preserved


def test_recovery_from_stable_phase_is_noop():
    engine, _ = make_engine()
    engine.state.phase = Phase.NS_GREEN
    engine.state.desired = {Direction.NS: Signal.GREEN, Direction.EW: Signal.RED}
    engine.state.actual = dict(engine.state.desired)
    assert engine.recover_from_restart()["recovered"] is False
    assert engine.state.phase is Phase.NS_GREEN
