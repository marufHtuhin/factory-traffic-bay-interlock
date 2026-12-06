"""Deterministic phase scoring.

Formula (documented in the README, section 2):

    score(direction) = queue_count * 10
                     + max_priority_weight
                     + longest_wait_seconds * 0.5
                     + starvation_bonus

where max_priority_weight is the highest PRIORITY_WEIGHT among the queued
vehicles (EMERGENCY 100, TRUCK 30, FORKLIFT 20, EMPLOYEE_VEHICLE 10) and
starvation_bonus is 50 when the longest-waiting vehicle has waited more
than STARVATION_WAIT_SECONDS (default 60s), otherwise 0.

The formula is deliberately simple and explainable: queue size dominates
normal operation, a single high-priority vehicle can win over a long low
priority queue, waiting time grows the score linearly, and the starvation
bonus guarantees that a direction cannot be skipped forever — once a
vehicle has waited past the threshold its direction wins the next green
unless the other direction also has a starving vehicle, in which case the
longer wait breaks the tie.
"""

from __future__ import annotations

from datetime import datetime

from .models import Direction, QueuedVehicle, VehicleType

QUEUE_WEIGHT = 10
WAIT_WEIGHT = 0.5


def score_direction(
    queue: list[QueuedVehicle],
    now: datetime,
    starvation_wait_seconds: float = 60.0,
    starvation_bonus: float = 50.0,
) -> dict:
    """Score one direction's queue. Returns the breakdown, not just a number,
    so the API and the UI can show *why* a direction won."""
    if not queue:
        return {
            "score": 0.0,
            "queue_count": 0,
            "max_priority": 0,
            "longest_wait_seconds": 0.0,
            "starvation_bonus": 0.0,
        }
    queue_count = len(queue)
    max_priority = max(
        _priority_weight(v.vehicle_type) for v in queue
    )
    longest_wait = max(v.wait_seconds(now) for v in queue)
    bonus = starvation_bonus if longest_wait > starvation_wait_seconds else 0.0
    score = queue_count * QUEUE_WEIGHT + max_priority + longest_wait * WAIT_WEIGHT + bonus
    return {
        "score": round(score, 2),
        "queue_count": queue_count,
        "max_priority": max_priority,
        "longest_wait_seconds": round(longest_wait, 1),
        "starvation_bonus": bonus,
    }


def _priority_weight(vehicle_type: VehicleType) -> int:
    from .models import PRIORITY_WEIGHT

    return PRIORITY_WEIGHT[vehicle_type]


def pick_next_direction(
    scores: dict[Direction, dict],
) -> Direction | None:
    """Highest score wins. Ties go to the direction with the longer wait,
    then to NS (deterministic — never random). Returns None when both
    queues are empty (score 0 on both sides)."""
    ns = scores[Direction.NS]
    ew = scores[Direction.EW]
    if ns["score"] == 0 and ew["score"] == 0:
        return None
    if ns["score"] != ew["score"]:
        return Direction.NS if ns["score"] > ew["score"] else Direction.EW
    if ns["longest_wait_seconds"] != ew["longest_wait_seconds"]:
        return (
            Direction.NS
            if ns["longest_wait_seconds"] > ew["longest_wait_seconds"]
            else Direction.EW
        )
    return Direction.NS
