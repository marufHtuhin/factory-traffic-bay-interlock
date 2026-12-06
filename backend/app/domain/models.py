"""Domain value objects for the Factory Floor Traffic & Bay Interlock System.

Pure Python — no FastAPI, no SQLAlchemy, no I/O. The state machine in
engine.py is the only place that produces signal values, which is how the
safety invariants are enforced in code rather than by convention.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum


class Direction(str, Enum):
    NS = "NS"  # north-south corridor
    EW = "EW"  # east-west corridor

    def opposite(self) -> "Direction":
        return Direction.EW if self is Direction.NS else Direction.NS


class Signal(str, Enum):
    RED = "RED"
    YELLOW = "YELLOW"
    GREEN = "GREEN"


class Phase(str, Enum):
    """One phase is active at a time. A direction change always passes
    through YELLOW then ALL_RED — there is no direct GREEN -> GREEN path."""

    NS_GREEN = "NS_GREEN"
    NS_YELLOW = "NS_YELLOW"
    ALL_RED = "ALL_RED"
    EW_GREEN = "EW_GREEN"
    EW_YELLOW = "EW_YELLOW"


class Mode(str, Enum):
    AUTOMATIC = "AUTOMATIC"
    MANUAL = "MANUAL"
    EMERGENCY = "EMERGENCY"
    DEGRADED = "DEGRADED"


class VehicleType(str, Enum):
    EMERGENCY = "EMERGENCY"
    TRUCK = "TRUCK"
    FORKLIFT = "FORKLIFT"
    EMPLOYEE_VEHICLE = "EMPLOYEE_VEHICLE"


# Priority weights used by the scheduling formula (see scheduling.py).
# An emergency vehicle always outranks every other queue.
PRIORITY_WEIGHT: dict[VehicleType, int] = {
    VehicleType.EMERGENCY: 100,
    VehicleType.TRUCK: 30,
    VehicleType.FORKLIFT: 20,
    VehicleType.EMPLOYEE_VEHICLE: 10,
}


class ControllerStatus(str, Enum):
    ONLINE = "ONLINE"
    DEGRADED = "DEGRADED"
    OFFLINE = "OFFLINE"


class ControllerBehavior(str, Enum):
    """Simulated PLC behaviour for the next command the engine sends."""

    AUTO = "AUTO"  # acknowledge immediately and apply
    NACK = "NACK"  # explicitly reject the command
    OFFLINE = "OFFLINE"  # no response at all (command times out)
    DELAYED = "DELAYED"  # acknowledge after delay_ms


def signals_for_phase(phase: Phase) -> dict[Direction, Signal]:
    """The single source of truth for signal combinations.

    No other code constructs a signal pair, so a conflicting-green state
    cannot be produced by the engine. A runtime assertion in the engine
    double-checks this after every assignment.
    """
    if phase is Phase.NS_GREEN:
        return {Direction.NS: Signal.GREEN, Direction.EW: Signal.RED}
    if phase is Phase.NS_YELLOW:
        return {Direction.NS: Signal.YELLOW, Direction.EW: Signal.RED}
    if phase is Phase.EW_GREEN:
        return {Direction.NS: Signal.RED, Direction.EW: Signal.GREEN}
    if phase is Phase.EW_YELLOW:
        return {Direction.NS: Signal.RED, Direction.EW: Signal.YELLOW}
    return {Direction.NS: Signal.RED, Direction.EW: Signal.RED}  # ALL_RED


def green_direction(phase: Phase) -> Direction | None:
    if phase is Phase.NS_GREEN:
        return Direction.NS
    if phase is Phase.EW_GREEN:
        return Direction.EW
    return None


def yellow_phase(direction: Direction) -> Phase:
    return Phase.NS_YELLOW if direction is Direction.NS else Phase.EW_YELLOW


def green_phase(direction: Direction) -> Phase:
    return Phase.NS_GREEN if direction is Direction.NS else Phase.EW_GREEN


@dataclass
class QueuedVehicle:
    vehicle_id: str
    vehicle_type: VehicleType
    direction: Direction
    arrived_at: datetime
    sequence_no: int

    def wait_seconds(self, now: datetime) -> float:
        return max(0.0, (now - self.arrived_at).total_seconds())


@dataclass
class JunctionState:
    """Full serialisable state of one junction (also the DB snapshot shape)."""

    junction_id: str
    name: str
    mode: Mode = Mode.AUTOMATIC
    phase: Phase = Phase.ALL_RED
    desired: dict[Direction, Signal] = field(
        default_factory=lambda: {
            Direction.NS: Signal.RED,
            Direction.EW: Signal.RED,
        }
    )
    actual: dict[Direction, Signal] = field(
        default_factory=lambda: {
            Direction.NS: Signal.RED,
            Direction.EW: Signal.RED,
        }
    )
    queues: dict[Direction, list[QueuedVehicle]] = field(
        default_factory=lambda: {Direction.NS: [], Direction.EW: []}
    )
    # Direction the next green will serve once the clearance sequence ends.
    pending_green: Direction | None = None
    manual_until: datetime | None = None
    manual_direction: Direction | None = None
    controller_status: ControllerStatus = ControllerStatus.ONLINE
    controller_behavior: ControllerBehavior = ControllerBehavior.AUTO
    controller_delay_ms: int = 0
    # True while a command has been sent and no ACK/NACK has arrived yet.
    command_pending: bool = False
    last_event_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
