"""SQLite persistence via SQLAlchemy (sync engine, one RLock).

Three tables, all append-or-upsert — the audit log has no update or delete
path anywhere in the codebase, which is what makes it immutable:

* junctions — one row per junction: full snapshot of mode, phase, desired /
  actual signals, queues (JSON), controller behaviour. Saved after every
  state change, so a kill at any moment loses at most the in-flight
  operation.
* processed_events — every telemetry event_id ever applied, plus the last
  sequence_no per vehicle. Backs idempotency and out-of-order handling
  across restarts.
* audit_log — append-only history. Filterable by event type / direction /
  mode.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone

from sqlalchemy import (
    DateTime,
    Integer,
    String,
    Text,
    create_engine,
    desc,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker


class Base(DeclarativeBase):
    pass


class JunctionRow(Base):
    __tablename__ = "junctions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(60), nullable=False)
    mode: Mapped[str] = mapped_column(String(16), nullable=False)
    phase: Mapped[str] = mapped_column(String(16), nullable=False)
    desired_ns: Mapped[str] = mapped_column(String(8), nullable=False)
    desired_ew: Mapped[str] = mapped_column(String(8), nullable=False)
    actual_ns: Mapped[str] = mapped_column(String(8), nullable=False)
    actual_ew: Mapped[str] = mapped_column(String(8), nullable=False)
    queues_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    pending_green: Mapped[str | None] = mapped_column(String(4), nullable=True)
    manual_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    manual_direction: Mapped[str | None] = mapped_column(String(4), nullable=True)
    controller_status: Mapped[str] = mapped_column(String(16), nullable=False)
    controller_behavior: Mapped[str] = mapped_column(String(16), nullable=False)
    controller_delay_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class ProcessedEventRow(Base):
    __tablename__ = "processed_events"

    event_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    junction_id: Mapped[str] = mapped_column(String(64), nullable=False)
    vehicle_id: Mapped[str] = mapped_column(String(128), nullable=False)
    sequence_no: Mapped[int] = mapped_column(Integer, nullable=False)
    result: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class AuditRow(Base):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    junction_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    direction: Mapped[str | None] = mapped_column(String(4), nullable=True, index=True)
    mode: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    detail: Mapped[str] = mapped_column(Text, nullable=False)
    actor: Mapped[str] = mapped_column(String(32), nullable=False, default="system")


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value)


class Store:
    def __init__(self, database_url: str):
        self.engine = create_engine(
            database_url, connect_args={"check_same_thread": False}
        )
        self.Session = sessionmaker(bind=self.engine)
        self._lock = threading.RLock()

    def init_db(self) -> None:
        Base.metadata.create_all(self.engine)

    # -- junction snapshots -------------------------------------------------
    def save_snapshot(self, snap: dict) -> None:
        with self._lock, self.Session() as s:
            row = s.get(JunctionRow, snap["junction_id"])
            now = datetime.now(timezone.utc)
            values = {
                "name": snap["name"],
                "mode": snap["mode"],
                "phase": snap["phase"],
                "desired_ns": snap["desired"]["NS"],
                "desired_ew": snap["desired"]["EW"],
                "actual_ns": snap["actual"]["NS"],
                "actual_ew": snap["actual"]["EW"],
                "queues_json": json.dumps(snap["queues"]),
                "pending_green": snap["pending_green"],
                "manual_until": _parse_dt(snap["manual_until"]),
                "manual_direction": snap["manual_direction"],
                "controller_status": snap["controller_status"],
                "controller_behavior": snap["controller_behavior"],
                "controller_delay_ms": snap["controller_delay_ms"],
                "updated_at": now,
            }
            if row is None:
                row = JunctionRow(
                    id=snap["junction_id"],
                    created_at=_parse_dt(snap["created_at"]) or now,
                    **values,
                )
                s.add(row)
            else:
                for k, v in values.items():
                    setattr(row, k, v)
            s.commit()

    def load_all_snapshots(self) -> list[dict]:
        with self._lock, self.Session() as s:
            rows = s.query(JunctionRow).order_by(JunctionRow.id).all()
            return [self._row_to_snapshot(r) for r in rows]

    @staticmethod
    def _row_to_snapshot(r: JunctionRow) -> dict:
        queues = json.loads(r.queues_json or "{}")
        return {
            "junction_id": r.id,
            "name": r.name,
            "mode": r.mode,
            "phase": r.phase,
            "desired": {"NS": r.desired_ns, "EW": r.desired_ew},
            "actual": {"NS": r.actual_ns, "EW": r.actual_ew},
            "queues": queues,
            "pending_green": r.pending_green,
            "manual_until": r.manual_until.isoformat() if r.manual_until else None,
            "manual_direction": r.manual_direction,
            "controller_status": r.controller_status,
            "controller_behavior": r.controller_behavior,
            "controller_delay_ms": r.controller_delay_ms,
            "command_pending": False,
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "updated_at": r.updated_at.isoformat() if r.updated_at else None,
        }

    # -- processed events ---------------------------------------------------
    def record_processed_event(
        self, event_id: str, junction_id: str, vehicle_id: str, sequence_no: int, result: str
    ) -> None:
        with self._lock, self.Session() as s:
            if s.get(ProcessedEventRow, event_id) is not None:
                return
            s.add(
                ProcessedEventRow(
                    event_id=event_id,
                    junction_id=junction_id,
                    vehicle_id=vehicle_id,
                    sequence_no=sequence_no,
                    result=result,
                    created_at=datetime.now(timezone.utc),
                )
            )
            s.commit()

    def load_processed(self, junction_id: str) -> tuple[set[str], dict[str, int]]:
        with self._lock, self.Session() as s:
            rows = (
                s.query(ProcessedEventRow)
                .filter(ProcessedEventRow.junction_id == junction_id)
                .all()
            )
            ids = {r.event_id for r in rows}
            last_seq: dict[str, int] = {}
            for r in rows:
                last_seq[r.vehicle_id] = max(last_seq.get(r.vehicle_id, -1), r.sequence_no)
            return ids, last_seq

    # -- audit log (append-only) --------------------------------------------
    def append_audit(
        self,
        junction_id: str,
        event_type: str,
        direction: str | None,
        mode: str,
        detail: str,
        actor: str = "system",
    ) -> int:
        with self._lock, self.Session() as s:
            row = AuditRow(
                junction_id=junction_id,
                timestamp=datetime.now(timezone.utc),
                event_type=event_type,
                direction=direction,
                mode=mode,
                detail=detail,
                actor=actor,
            )
            s.add(row)
            s.commit()
            return row.id

    def history(
        self,
        junction_id: str,
        event_type: str | None = None,
        direction: str | None = None,
        mode: str | None = None,
        limit: int = 200,
    ) -> list[dict]:
        with self._lock, self.Session() as s:
            q = s.query(AuditRow).filter(AuditRow.junction_id == junction_id)
            if event_type:
                q = q.filter(AuditRow.event_type == event_type)
            if direction:
                q = q.filter(AuditRow.direction == direction)
            if mode:
                q = q.filter(AuditRow.mode == mode)
            rows = q.order_by(desc(AuditRow.id)).limit(max(1, min(limit, 1000))).all()
            return [
                {
                    "id": r.id,
                    "junction_id": r.junction_id,
                    "timestamp": r.timestamp.isoformat(),
                    "event_type": r.event_type,
                    "direction": r.direction,
                    "mode": r.mode,
                    "detail": r.detail,
                    "actor": r.actor,
                }
                for r in rows
            ]
