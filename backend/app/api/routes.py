"""REST transport layer. Thin by design: every route validates, calls the
service, and maps service exceptions to HTTP statuses. No business logic
lives here — the domain engine owns the rules, the service owns the locks
and timers.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request

from ..services.service import CommandRejected, JunctionNotFound
from .schemas import (
    CommandIn,
    ControllerAckIn,
    JunctionCreateIn,
    TelemetryEventIn,
)

router = APIRouter(prefix="/api")


def _service(request: Request):
    return request.app.state.service


@router.get("/health")
async def health(request: Request):
    service = _service(request)
    return {
        "status": "ok",
        "service": "factory-traffic-bay-interlock",
        "junctions": len(service.engines),
    }


@router.get("/junctions")
async def list_junctions(request: Request):
    return {"junctions": _service(request).list_junctions()}


@router.post("/junctions", status_code=201)
async def create_junction(payload: JunctionCreateIn, request: Request):
    state = await _service(request).create_junction(payload.name)
    return state


@router.get("/junctions/{junction_id}")
async def get_junction(junction_id: str, request: Request):
    try:
        return _service(request).get_state(junction_id)
    except JunctionNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/junctions/{junction_id}/history")
async def get_history(
    junction_id: str,
    request: Request,
    event_type: str | None = Query(default=None),
    direction: str | None = Query(default=None),
    mode: str | None = Query(default=None),
    limit: int = Query(default=200, ge=1, le=1000),
):
    try:
        entries = _service(request).history(
            junction_id, event_type, direction, mode, limit
        )
    except JunctionNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"junction_id": junction_id, "entries": entries, "count": len(entries)}


@router.post("/junctions/{junction_id}/commands")
async def post_command(junction_id: str, payload: CommandIn, request: Request):
    service = _service(request)
    try:
        return await service.command(
            junction_id, payload.command.value,
            payload.direction.value if payload.direction else None,
        )
    except JunctionNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except CommandRejected as exc:
        raise HTTPException(status_code=409, detail=exc.reason) from exc


@router.post("/telemetry/events")
async def post_telemetry(payload: TelemetryEventIn, request: Request):
    service = _service(request)
    try:
        return await service.apply_telemetry(payload.model_dump(mode="json"))
    except JunctionNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/controller/ack")
async def post_controller_ack(payload: ControllerAckIn, request: Request):
    service = _service(request)
    try:
        return await service.set_controller_behavior(
            payload.junction_id, payload.behavior.value, payload.delay_ms
        )
    except JunctionNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
