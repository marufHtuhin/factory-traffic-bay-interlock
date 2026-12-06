"""Request/response schemas for the REST transport layer.

Validation rejects malformed payloads with HTTP 422 before anything
reaches the domain engine. Note the two deliberate additions to the spec's
telemetry schema, documented in README section 4:

* ``direction`` (required) — the spec's event fields name no direction,
  but a junction cannot queue a vehicle without one.
* ``junction_id`` (optional) — defaults to Junction A when omitted.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum

from pydantic import BaseModel, Field


class DirectionIn(str, Enum):
    NS = "NS"
    EW = "EW"


class VehicleTypeIn(str, Enum):
    EMERGENCY = "EMERGENCY"
    TRUCK = "TRUCK"
    FORKLIFT = "FORKLIFT"
    EMPLOYEE_VEHICLE = "EMPLOYEE_VEHICLE"


class TelemetryEventType(str, Enum):
    VEHICLE_ARRIVED = "VEHICLE_ARRIVED"
    VEHICLE_CLEARED = "VEHICLE_CLEARED"


class TelemetryEventIn(BaseModel):
    event_id: str = Field(..., min_length=1, max_length=128)
    vehicle_id: str = Field(..., min_length=1, max_length=128)
    vehicle_type: VehicleTypeIn
    direction: DirectionIn
    event_type: TelemetryEventType
    sequence_no: int = Field(..., ge=0)
    timestamp: datetime
    junction_id: str | None = Field(default=None, max_length=64)


class CommandName(str, Enum):
    MANUAL_GREEN_REQUEST = "MANUAL_GREEN_REQUEST"
    RETURN_TO_AUTOMATIC = "RETURN_TO_AUTOMATIC"


class CommandIn(BaseModel):
    command: CommandName
    direction: DirectionIn | None = None


class ControllerBehaviorIn(str, Enum):
    AUTO = "AUTO"
    NACK = "NACK"
    OFFLINE = "OFFLINE"
    DELAYED = "DELAYED"


class ControllerAckIn(BaseModel):
    junction_id: str = Field(..., min_length=1, max_length=64)
    behavior: ControllerBehaviorIn
    delay_ms: int = Field(default=0, ge=0, le=10_000)


class JunctionCreateIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=60)
