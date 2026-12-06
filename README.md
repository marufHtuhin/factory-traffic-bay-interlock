# Factory Floor Traffic & Bay Interlock System

An internal Factory Logistics & Bay Interlock System for a manufacturing
plant. Forklifts, AGVs, delivery trucks, and emergency vehicles share narrow
internal corridors at a junction; this system controls the signals, ingests
vehicle telemetry, schedules green phases deterministically, and gives
operators a live console — with safety invariants enforced in code, not just
documented.

Built for the CSI Smart Tech Full-Stack Developer Intern assessment
(job code CSI-FSDI-DEC26). The specification PDF is titled "Factory Floor
Traffic & Bay Interlock System" (5–6 hour window; partial submissions
accepted).

## Quickstart

```bash
# Backend (FastAPI + SQLite) — from the repo root
cd backend
python -m venv .venv
# Windows:  .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
# API docs: http://localhost:8000/docs

# Frontend (React + Vite + TypeScript) — from the repo root, second terminal
cd frontend
npm install
npm run dev        # http://localhost:5173 (proxies /api to :8000)
# or: npm run build && npm run preview   # http://localhost:4173
```

No API keys, no paid services, no external dependencies at runtime. The
first start seeds **Junction A** and creates `factory_interlock.db`
(SQLite) in `backend/`. Every value below has a default; see
`backend/.env.example` for the full list.

---

## 1. Architecture & Concurrency Strategy

### Overview

```text
                    +------------------+
                    |  Operator Console |
                    |  React + Vite    |  polls state + history every 2s
                    +--------+---------+
                             | HTTP (REST)
+------------+   +----------v-----------+   +-----------------+
|  Transport |   |   Domain Engine      |   |  Persistence    |
|  FastAPI   +--->|  state machine,      +--->|  SQLite         |
|  routes    |   |  scheduling, safety  |   |  junctions,     |
|  (thin)    |   |  invariants (pure    |   |  processed      |
+------------+   |  Python, no I/O)     |   |  events, audit  |
                 +----------+-----------+   +--------+--------+
                            |                        ^
                            | commands               | snapshot after
                            v                        | every mutation
                 +------------------+              |
                 | Controller Adapter|--------------+
                 | simulated PLC     |  ACK / NACK / OFFLINE / DELAYED
                 +------------------+
```

The layers are separated so each can be reasoned about — and tested — in
isolation:

| Layer | Location | Responsibility |
|---|---|---|
| Transport | `backend/app/api/` | Validate payloads (422 on malformed), map service results/exceptions to HTTP statuses. No business logic. |
| Domain engine | `backend/app/domain/` | The state machine, scheduling formula, and all four safety invariants. Pure Python: no FastAPI, no SQLAlchemy, no I/O. Testable without HTTP or a browser. |
| Service | `backend/app/services/` | Owns engines, per-junction locks, phase timers, command timeouts, and crash recovery. Knows nothing about HTTP. |
| Persistence | `backend/app/persistence/` | SQLAlchemy models for junction snapshots, processed events, and the append-only audit log. |
| Controller adapter | `backend/app/adapters/` | Simulates the physical PLC: applies desired signals on ACK, rejects on NACK, stays silent on OFFLINE, applies late on DELAYED. |
| Console | `frontend/src/` | Live intersection view, operator controls, stress test, filterable audit history, junction management. Polling (2s). |

The engine never hardcodes a junction: every junction is an instance of
`JunctionEngine` keyed by id, and Junctions B–D are created through
`POST /api/junctions` exactly like Junction A.

### Concurrency strategy

The threat model is the one in the specification: telemetry events and
operator commands arriving milliseconds apart must not corrupt the state
machine.

1. **One asyncio lock per junction.** Every mutation of a junction
   (telemetry, command, timer advance, controller callback) runs inside
   that junction's `asyncio.Lock`. Events are therefore applied strictly
   in arrival order; two concurrent requests can never interleave a
   read-modify-write on the same junction. Different junctions proceed
   independently.
2. **Single-writer persistence.** The SQLite store serialises all writes
   behind a `threading.RLock`, and the engine's snapshot is saved after
   every state change (the `emit` hook writes the audit row and the
   snapshot together), so a kill at any moment loses at most the
   in-flight operation.
3. **Idempotency at the boundary.** `processed_events.event_id` is a
   primary key. A retried event returns the original result without
   re-applying; per-vehicle `sequence_no` is tracked and stale sequences
   are ignored, so out-of-order delivery can never rewrite newer state.
4. **No blocking work in request handlers.** Phase timing lives in
   background `asyncio` tasks (one per junction) that only ever call
   `engine.advance_phase()`. No `sleep()` — blocking or otherwise —
   appears in any request handler. The simulated controller's delayed ACK
   is also a background task.
5. **Timers park when idle.** A junction sitting in `ALL_RED` with empty
   queues runs no timer at all; the next arrival or command wakes the
   loop. This keeps the audit log free of idle noise.

---

## 2. Scheduling & State Machine

### Phases and the mandatory clearance sequence

A junction is always in exactly one phase. Signals are produced only by
`signals_for_phase()` in `domain/models.py`, and every assignment of
desired or actual signals is followed by a runtime assertion that both
directions are never GREEN at once.

| From | Trigger | To | Desired signals | Notes |
|---|---|---|---|---|
| `ALL_RED` | Timer (2s) or manual/emergency request | `NS_GREEN` / `EW_GREEN` | That direction GREEN, other RED | First green after creation, or after a clearance. From `ALL_RED` a manual green is granted directly — everything is already red, so no clearance is needed. |
| `NS_GREEN` / `EW_GREEN` | Green timer expires (default 20s), other direction wins the score | `NS_YELLOW` / `EW_YELLOW` | Green direction YELLOW, other RED | Clearance starts. |
| `NS_GREEN` / `EW_GREEN` | Green timer expires, same direction still wins (or both queues empty) | Same phase | Unchanged | **Green extension, not a transition.** The phase stays GREEN and only its timer restarts — no GREEN → GREEN step ever occurs. |
| `NS_YELLOW` / `EW_YELLOW` | Timer (5s) | `ALL_RED` | Both RED | |
| `ALL_RED` | Timer (2s), no vehicles waiting | `ALL_RED` (parked) | Both RED | No timer runs while parked; the next arrival wakes the loop. |
| Any phase | Controller NACK / command timeout | `DEGRADED` (mode) | Desired unchanged, actual stays as last confirmed | Automatic transitions pause until an ACK re-syncs desired and actual. |
| `DEGRADED` | Controller ACK (via AUTO behaviour + RETURN_TO_AUTOMATIC) | `AUTOMATIC` | Actual becomes desired | Recovery is logged. |

Direct GREEN → GREEN transitions do not exist in the code: the only
phase changes are the ones in this table, and `advance_phase()` is the
only function that changes phases.

### Scheduling formula

At each green expiry the engine scores both directions and grants the
next green to the higher score (ties: longer wait wins, then NS — never
random):

```text
score(direction) = queue_count × 10
                 + max_priority_weight
                 + longest_wait_seconds × 0.5
                 + starvation_bonus
```

| Vehicle type | Priority weight |
|---|---|
| EMERGENCY | 100 |
| TRUCK | 30 |
| FORKLIFT | 20 |
| EMPLOYEE_VEHICLE | 10 |

`starvation_bonus` is 50 when the longest-waiting vehicle in that
direction has waited more than 60 seconds, otherwise 0.

Worked examples (wait measured from server receipt of the arrival):

* 2 trucks waited 10s: `2 × 10 + 30 + 10 × 0.5 + 0 = 55.0`
* 1 forklift waited 70s: `1 × 10 + 20 + 70 × 0.5 + 50 = 115.0`
* Empty queue: `0`

The formula is deliberately explainable: queue size dominates normal
operation, one high-priority vehicle can beat a long low-priority queue,
waiting time grows the score linearly, and the starvation bonus
guarantees a direction cannot be skipped forever.

### Modes

| Mode | Entered when | Exited when |
|---|---|---|
| `AUTOMATIC` | Default; green granted by score. | Manual request, emergency arrival, controller fault. |
| `MANUAL` | Operator sends `MANUAL_GREEN_REQUEST`. Green goes to the requested direction through the clearance sequence (or directly from `ALL_RED`). | `RETURN_TO_AUTOMATIC`, or expiry after 120s (evaluated at the next phase boundary). |
| `EMERGENCY` | An `EMERGENCY` vehicle arrives. Preempts immediately via the safe transition; overrides MANUAL (the override is cancelled and logged). | The last emergency vehicle clears; returns to `AUTOMATIC`. |
| `DEGRADED` | Controller NACKs a command, or a command times out (2s, no ACK). Desired ≠ actual; transitions pause. | Controller behaviour back to AUTO and `RETURN_TO_AUTOMATIC` re-sends the desired state; a successful ACK re-syncs and restores `AUTOMATIC`. |

### Operator-command policy (arbitration)

* **One command at a time during clearance.** A manual request while
  the phase is YELLOW is rejected with HTTP 409.
* **Emergency beats manual.** A manual request during `EMERGENCY` is
  rejected (409). An emergency arriving during `MANUAL` cancels the
  override and preempts.
* **Manual override expiration.** 120s (configurable). Expiry returns
  the junction to `AUTOMATIC`; the green in progress is not cut short —
  the next green is chosen by score.
* **Conflicting operator commands.** The latest accepted command wins;
  a command that arrives while a clearance is running is rejected
  rather than queued, so the operator always gets an explicit answer.
* **DEGRADED locks out manual control.** A manual request while
  `DEGRADED` is rejected; the controller fault must be resolved first.
* **No direct state writes, ever.** There is no endpoint that accepts a
  signal state. Clients submit intents (`MANUAL_GREEN_REQUEST`,
  `RETURN_TO_AUTOMATIC`, telemetry events); the engine decides what the
  signals become.

---

## 3. Crash Recovery Protocol

State that must survive a restart: junction mode, phase, desired/actual
signals, queues, controller behaviour, and the audit log.

1. **Write-ahead snapshot.** After every state change the service
   persists the full junction snapshot (mode, phase, signals, queues as
   JSON, controller behaviour) and the audit row in the same step. The
   audit log is append-only — no update or delete path exists.
2. **Idempotency survives restarts.** `processed_events` (event ids and
   last sequence number per vehicle) is a persistent table, so a retried
   event after a restart is still recognised as a duplicate.
3. **Startup recovery.** On start, each junction is restored from its
   snapshot and `recover_from_restart()` runs:
   * If the junction was mid-transition (`YELLOW` / `ALL_RED`) or
     desired ≠ actual when it died, it is restored to **`ALL_RED` +
     `AUTOMATIC`**, with `pending_green` and any in-flight command
     cleared. `ALL_RED` is the only state that is safe by construction.
   * Queues are preserved exactly as persisted.
   * A `RECOVERY` audit entry records what was found and what was done.
   * If the junction was in a stable GREEN phase, it is restored as-is
     and its timer restarts.
4. **Timers restart from the recovered phase.** After recovery the
   background timer resumes: `ALL_RED` (2s) → next green by score.
5. **Killed mid-transition — the exact scenario.** Suppose the process
   is killed while `EW` is YELLOW on the way to an `NS` green. The last
   persisted snapshot has phase `EW_YELLOW`, desired `EW=YELLOW`,
   actual `EW=GREEN`. On restart the junction is forced to `ALL_RED`,
   both signals RED, mode `AUTOMATIC`, and the `RECOVERY` entry notes
   the mid-transition restore. The queued vehicles are still there, so
   the next green is chosen by score — no vehicle is lost, and at no
   point are both directions GREEN.

**Limits of this design (stated plainly):** recovery is single-process
and file-based — the SQLite file must live on persistent disk (it does:
`backend/factory_interlock.db` by default). There is no distributed
lock, so two backend processes must never share one database file. A
kill *during* a snapshot write could leave the last operation
unpersisted; the audit log would then show the operation as missing
rather than half-applied, because snapshot and audit row are written
together. True write-ahead logging with a two-phase commit is a next
step, not a claim made here.

---

## 4. Assumptions / Questions / Requirement Issues

1. **Telemetry schema additions.** The specification's event fields
   (`event_id`, `vehicle_id`, `vehicle_type`, `sequence_no`,
   `timestamp`) name neither a junction nor a direction, and a junction
   cannot queue a vehicle without a direction. The API therefore
   requires `direction` (`NS` | `EW`) and accepts an optional
   `junction_id`, which defaults to Junction A. Both are documented on
   the endpoint and validated with 422 on bad values.
2. **Title discrepancy.** The PDF header reads "BACKEND DEVELOPER INTERN
   ASSESSMENT (V3)" while the submission form calls it a Full-Stack
   Developer Intern assessment. Both backend and frontend were built.
3. **Green duration is not specified.** The spec fixes YELLOW (5s) and
   ALL_RED (2s) but not the green interval. Default is 20s, configurable
   via `GREEN_SECONDS`.
4. **Chosen constants, all configurable:** manual override TTL 120s
   (`MANUAL_OVERRIDE_TTL_SECONDS`), controller command timeout 2s
   (`COMMAND_TIMEOUT_SECONDS`), starvation threshold 60s and bonus 50
   (`STARVATION_WAIT_SECONDS`, `STARVATION_BONUS`).
5. **Wait time is measured from server receipt** of the arrival event,
   not from the client-supplied `timestamp`, so client clock skew cannot
   distort scoring. The client timestamp is stored for audit only.
6. **Sequence numbers are monotonic per vehicle.** A lower-or-equal
   sequence for a known vehicle is treated as stale and ignored; the
   event is logged as `TELEMETRY_STALE`.
7. **Queue identity is `vehicle_id`.** An arrival for a vehicle that is
   already queued is a duplicate (no double count). A `VEHICLE_CLEARED`
   for a vehicle that is not queued is a no-op — the queue can never go
   below zero by construction (removal from a list).
8. **Controller simulation is per junction** and is set through
   `POST /api/controller/ack` (`AUTO` | `NACK` | `OFFLINE` | `DELAYED`
   with `delay_ms`). A delayed ACK that arrives after the command
   timeout first puts the junction in `DEGRADED`, then recovers it when
   the ACK lands — that race is intentional and visible in the console.
9. **No authentication.** The system is an internal plant tool per the
   specification; the assessment scope has no auth requirement. Adding
   operator accounts and an audit `actor` per user is a next step.
10. **MQTT is not implemented.** The specification lists it as
    optional/bonus; the REST transport covers every required behaviour.
    See section 5.
11. **Polling, not WebSocket/SSE.** The specification explicitly allows
    polling; the console polls state and history every 2 seconds.
12. **CORS origins are explicit, plus Private Network Access.** The API
    allows the localhost console origins and any extra origins in
    `CORS_ORIGINS` (comma-separated). This matters in practice: when the
    console is opened through a dev tunnel, the browser sends that tunnel
    origin, and preflights from an unlisted origin are rejected with
    400 ("Disallowed CORS origin") — the console then reports BACKEND
    OFFLINE while the terminal fills with 400s. The API also answers
    Chrome's Private Network Access preflights
    (`Access-Control-Allow-Private-Network`), which a public page
    calling a localhost API otherwise fails. Set `CORS_ORIGINS` to the
    tunnel URL when demoing through a tunnel; localhost needs no setting.

---

## 5. Implementation Status & Next Steps

### Complete

* **Domain engine** (`backend/app/domain/`): state machine, all four
  safety invariants enforced in code (plus a runtime assertion against
  conflicting greens), deterministic scoring, emergency preemption,
  manual override with expiry, desired-vs-actual tracking with
  DEGRADED/FAIL_SAFE.
* **Transport** (`backend/app/api/`): all nine endpoints below, pydantic
  validation (422), 404 for unknown junctions, 409 for rejected
  commands, idempotent telemetry with dedupe and stale-sequence handling.
* **Persistence** (`backend/app/persistence/`): SQLite snapshots,
  processed-event table, append-only audit log; crash recovery verified
  by killing the server mid-transition (`kill -9`) and restarting —
  state, queues, and audit history intact, `RECOVERY` entry written.
* **Controller simulation**: AUTO / NACK / OFFLINE / DELAYED (with
  configurable delay) plus command timeout → DEGRADED → ACK recovery.
* **Operator console** (`frontend/`): live SVG intersection with
  desired-vs-actual lamps, queue chips with per-vehicle clear, mode
  badge, score breakdown, manual override, controller behaviour
  buttons, 1-click concurrent stress test (5 simultaneous events),
  filterable audit history, junction switcher + create form, loading
  and disabled states, error banner when the backend is unreachable.
* **Tests**: 34 backend tests, all passing (`pytest tests/`), covering
  every invariant, the scoring formula with exact numbers, idempotency,
  ordering, emergency/manual arbitration, controller divergence, crash
  recovery, and persistence across a real restart. Frontend: `tsc`
  strict + `vite build` clean; the console was exercised live in a real
  browser (21 scripted UI checks: every control, the stress test,
  filters, junction creation, DEGRADED flow, backend-down banner).

### Partial / not implemented

* **MQTT transport** — not implemented (spec: optional/bonus).
* **Authentication / per-operator audit actor** — not implemented;
  the audit log records `actor: "system"` / `"operator"` only.
* **Frontend automated tests** — none. Verification was the live
  browser exercise above plus strict typecheck and build. Component
  tests (Vitest + Testing Library) are the first testing next step.
* **WebSocket/SSE live updates** — polling (2s) is implemented, which
  the specification allows; push updates are a next step.

### Next steps (in order)

1. MQTT transport for the PLC link (retain the REST API as-is).
2. Operator authentication and per-user audit actors.
3. Frontend component tests.
4. Multi-process deployment notes: one writer per database file, or a
   move to PostgreSQL with row locking (the engine is already
   persistence-agnostic behind the store).
5. Configurable per-junction timing (green/yellow/all-red per junction
   instead of global).

---

## 6. AI / Tool Usage

This project was built with **Muse** (Meta's personal AI agent). Muse
wrote the architecture, the backend and frontend code, the tests, and
this README from the assessment specification, and ran the full test
suite and the live verification pass (API flow, kill-and-restart
recovery, and a scripted browser exercise of every console control).

Md. Maruf Hasan Tuhin is the candidate of record: he set the stack
(FastAPI + SQLite + React), approved the plan, and is responsible for
this submission — including being able to explain every design decision
in it at the next interview stage. No other AI tool was used. No code
was copied from another project; the implementation is original to this
assessment.

---

## API Reference

Base URL: `http://localhost:8000`. Interactive docs: `/docs` (Swagger UI).

| Method | Endpoint | Purpose | Success | Errors |
|---|---|---|---|---|
| GET | `/api/health` | Liveness + junction count | 200 | — |
| GET | `/api/junctions` | List all junctions with live state | 200 | — |
| POST | `/api/junctions` | Create a junction `{name}` | 201 | 422 bad name |
| GET | `/api/junctions/{id}` | Full live state of one junction | 200 | 404 unknown |
| GET | `/api/junctions/{id}/history?event_type=&direction=&mode=&limit=` | Filterable audit log, newest first | 200 | 404 unknown |
| POST | `/api/junctions/{id}/commands` | `MANUAL_GREEN_REQUEST` (+`direction`) or `RETURN_TO_AUTOMATIC` | 200 | 404, 409 rejected, 422 |
| POST | `/api/telemetry/events` | `VEHICLE_ARRIVED` / `VEHICLE_CLEARED` (idempotent) | 200 | 404, 422 malformed |
| POST | `/api/controller/ack` | Set controller behaviour `{junction_id, behavior, delay_ms}` | 200 | 404, 422 |

Telemetry event body:

```json
{
  "event_id": "evt-9f2c1a",
  "vehicle_id": "truck-104",
  "vehicle_type": "TRUCK",
  "direction": "NS",
  "event_type": "VEHICLE_ARRIVED",
  "sequence_no": 12,
  "timestamp": "2026-12-06T23:00:00Z",
  "junction_id": "j-fcb9903f"
}
```

A machine-readable collection with one example per endpoint is in
`docs/api-collection.http` (REST Client / IntelliJ format).

## Configuration

All variables are optional; defaults are the specification values.

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | `sqlite:///./factory_interlock.db` | SQLite file (relative to `backend/`). |
| `GREEN_SECONDS` | `20` | Green interval per direction. |
| `YELLOW_SECONDS` | `5` | Clearance yellow (spec). |
| `ALL_RED_SECONDS` | `2` | Clearance all-red (spec). |
| `MANUAL_OVERRIDE_TTL_SECONDS` | `120` | Manual override lifetime. |
| `COMMAND_TIMEOUT_SECONDS` | `2` | Controller ACK timeout. |
| `STARVATION_WAIT_SECONDS` / `STARVATION_BONUS` | `60` / `50` | Starvation protection. |
| `FRONTEND_ORIGIN` | `http://localhost:5173` | CORS origin for the console. |
| `CORS_ORIGINS` | _(empty)_ | Extra CORS origins, comma-separated — e.g. a dev-tunnel URL such as `https://ktnpf28r-4173.asse.devtunnels.ms` when the console is opened through a tunnel. Without it, the browser's preflights from that origin are rejected with 400 and the console reports BACKEND OFFLINE. |
| `PORT` | `8000` | Backend port. |

## Project Structure

```text
.
├── README.md
├── backend/
│   ├── requirements.txt
│   ├── app/
│   │   ├── main.py            # FastAPI app, lifespan, CORS
│   │   ├── config.py          # env config with defaults
│   │   ├── domain/            # models, engine, scheduling (pure Python)
│   │   ├── services/          # service: locks, timers, recovery
│   │   ├── persistence/       # SQLAlchemy store (snapshots, audit)
│   │   ├── adapters/          # simulated PLC controller
│   │   └── api/               # routes + pydantic schemas
│   └── tests/
│       ├── test_engine.py     # invariant + scheduling tests
│       └── test_api.py        # transport + persistence tests
├── frontend/
│   ├── package.json
│   ├── vite.config.ts
│   └── src/
│       ├── App.tsx            # console shell, polling, junction bar
│       ├── api.ts             # typed API client
│       └── components/
│           ├── Intersection.tsx   # live diagram + scores
│           ├── ControlPanel.tsx   # arrivals, override, controller, stress test
│           └── History.tsx        # filterable audit table
└── docs/
    └── api-collection.http    # example request per endpoint
```

## Tests

```bash
cd backend
python -m pytest tests/ -q     # 34 passed
cd ../frontend
npm run build                  # tsc strict + vite build, clean
```
