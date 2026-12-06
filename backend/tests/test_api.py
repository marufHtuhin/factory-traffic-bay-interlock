"""API tests: transport validation, idempotency, emergency/manual flows,
controller simulation, history filters, and persistence across restarts.

Each test opens its own TestClient (fresh service, same test database),
so the persistence test can restart the app and prove state survives.
"""

import time
import uuid

from fastapi.testclient import TestClient

from app.main import app


def client():
    return TestClient(app)


def new_junction(c):
    """A fresh junction per test, so queued vehicles from other tests can
    never leak into assertions."""
    r = c.post("/api/junctions", json={"name": f"J-{uuid.uuid4().hex[:6]}"})
    assert r.status_code == 201
    return r.json()["junction_id"]


def telemetry(event_id, vehicle_id, vehicle_type, direction, event_type, seq, junction_id=None):
    body = {
        "event_id": event_id,
        "vehicle_id": vehicle_id,
        "vehicle_type": vehicle_type,
        "direction": direction,
        "event_type": event_type,
        "sequence_no": seq,
        "timestamp": "2026-12-06T22:00:00Z",
    }
    if junction_id:
        body["junction_id"] = junction_id
    return body


def test_health():
    with client() as c:
        r = c.get("/api/health")
        assert r.status_code == 200
        assert r.json()["status"] == "ok"


def test_create_and_list_junctions():
    with client() as c:
        r = c.post("/api/junctions", json={"name": "Junction B"})
        assert r.status_code == 201
        assert r.json()["name"] == "Junction B"
        assert r.json()["phase"] == "ALL_RED"
        names = [j["name"] for j in c.get("/api/junctions").json()["junctions"]]
        assert "Junction B" in names
        assert "Junction A" in names


def test_telemetry_validation_rejects_malformed():
    with client() as c:
        jid = new_junction(c)
        # Unknown vehicle type.
        r = c.post("/api/telemetry/events", json=telemetry("e1", "t1", "SPACESHIP", "NS", "VEHICLE_ARRIVED", 1, jid))
        assert r.status_code == 422
        # Missing direction.
        body = telemetry("e1", "t1", "TRUCK", "NS", "VEHICLE_ARRIVED", 1, jid)
        del body["direction"]
        assert c.post("/api/telemetry/events", json=body).status_code == 422
        # Negative sequence number.
        body = telemetry("e1", "t1", "TRUCK", "NS", "VEHICLE_ARRIVED", -1, jid)
        assert c.post("/api/telemetry/events", json=body).status_code == 422


def test_telemetry_apply_and_duplicate():
    with client() as c:
        jid = new_junction(c)
        r = c.post("/api/telemetry/events", json=telemetry("dup-1", "truck-1", "TRUCK", "NS", "VEHICLE_ARRIVED", 1, jid))
        assert r.status_code == 200
        assert r.json()["status"] == "applied"
        assert r.json()["state"]["queue_counts"]["NS"] == 1
        r = c.post("/api/telemetry/events", json=telemetry("dup-1", "truck-1", "TRUCK", "NS", "VEHICLE_ARRIVED", 1, jid))
        assert r.json()["status"] == "duplicate"
        assert r.json()["state"]["queue_counts"]["NS"] == 1


def test_telemetry_stale_sequence_ignored():
    with client() as c:
        jid = new_junction(c)
        c.post("/api/telemetry/events", json=telemetry("s-1", "truck-9", "TRUCK", "EW", "VEHICLE_ARRIVED", 5, jid))
        r = c.post("/api/telemetry/events", json=telemetry("s-2", "truck-9", "TRUCK", "EW", "VEHICLE_ARRIVED", 3, jid))
        assert r.json()["status"] == "stale"
        state = c.get(f"/api/junctions/{jid}").json()
        assert state["queue_counts"]["EW"] == 1


def test_clear_empty_queue_is_noop():
    with client() as c:
        jid = new_junction(c)
        r = c.post("/api/telemetry/events", json=telemetry("c-1", "ghost", "TRUCK", "NS", "VEHICLE_CLEARED", 1, jid))
        assert r.json()["status"] == "noop"
        assert r.json()["state"]["queue_counts"]["NS"] == 0


def test_emergency_preemption_via_api():
    with client() as c:
        jid = new_junction(c)
        c.post("/api/telemetry/events", json=telemetry("em-0", "truck-2", "TRUCK", "NS", "VEHICLE_ARRIVED", 1, jid))
        r = c.post("/api/telemetry/events", json=telemetry("em-1", "amb-1", "EMERGENCY", "EW", "VEHICLE_ARRIVED", 1, jid))
        assert r.json()["status"] == "applied"
        state = c.get(f"/api/junctions/{jid}").json()
        assert state["mode"] == "EMERGENCY"
        # Clearing the emergency returns the junction to AUTOMATIC.
        c.post("/api/telemetry/events", json=telemetry("em-2", "amb-1", "EMERGENCY", "EW", "VEHICLE_CLEARED", 2, jid))
        state = c.get(f"/api/junctions/{jid}").json()
        assert state["mode"] == "AUTOMATIC"


def test_manual_override_and_rejections():
    with client() as c:
        jid = new_junction(c)
        r = c.post(f"/api/junctions/{jid}/commands", json={"command": "MANUAL_GREEN_REQUEST", "direction": "EW"})
        assert r.status_code == 200
        assert r.json()["mode"] == "MANUAL"
        # Missing direction for a manual request.
        r = c.post(f"/api/junctions/{jid}/commands", json={"command": "MANUAL_GREEN_REQUEST"})
        assert r.status_code == 409
        # Manual request during an emergency is locked out.
        c.post("/api/telemetry/events", json=telemetry("m-1", "amb-2", "EMERGENCY", "NS", "VEHICLE_ARRIVED", 1, jid))
        r = c.post(f"/api/junctions/{jid}/commands", json={"command": "MANUAL_GREEN_REQUEST", "direction": "EW"})
        assert r.status_code == 409
        # Return to automatic (rejected during emergency), then clear and retry.
        r = c.post(f"/api/junctions/{jid}/commands", json={"command": "RETURN_TO_AUTOMATIC"})
        assert r.status_code == 409
        c.post("/api/telemetry/events", json=telemetry("m-2", "amb-2", "EMERGENCY", "NS", "VEHICLE_CLEARED", 2, jid))
        r = c.post(f"/api/junctions/{jid}/commands", json={"command": "RETURN_TO_AUTOMATIC"})
        assert r.status_code == 200
        assert r.json()["mode"] == "AUTOMATIC"


def test_controller_nack_degrades_and_recovers():
    with client() as c:
        jid = new_junction(c)
        r = c.post("/api/controller/ack", json={"junction_id": jid, "behavior": "NACK"})
        assert r.status_code == 200
        r = c.post(f"/api/junctions/{jid}/commands", json={"command": "MANUAL_GREEN_REQUEST", "direction": "NS"})
        assert r.json()["state"]["mode"] == "DEGRADED"
        assert r.json()["state"]["signals_diverged"] is True
        # Fix the controller, then return to automatic to re-sync.
        c.post("/api/controller/ack", json={"junction_id": jid, "behavior": "AUTO"})
        r = c.post(f"/api/junctions/{jid}/commands", json={"command": "RETURN_TO_AUTOMATIC"})
        assert r.json()["mode"] == "AUTOMATIC"
        assert r.json()["state"]["signals_diverged"] is False


def test_controller_offline_timeout_degrades():
    with client() as c:
        jid = new_junction(c)
        c.post("/api/controller/ack", json={"junction_id": jid, "behavior": "OFFLINE"})
        r = c.post(f"/api/junctions/{jid}/commands", json={"command": "MANUAL_GREEN_REQUEST", "direction": "EW"})
        assert r.json()["state"]["command_pending"] is True
        time.sleep(0.6)  # command timeout is 0.3s in tests
        state = c.get(f"/api/junctions/{jid}").json()
        assert state["mode"] == "DEGRADED"
        c.post("/api/controller/ack", json={"junction_id": jid, "behavior": "AUTO"})
        r = c.post(f"/api/junctions/{jid}/commands", json={"command": "RETURN_TO_AUTOMATIC"})
        assert r.json()["mode"] == "AUTOMATIC"


def test_controller_delayed_ack_applies():
    with client() as c:
        jid = new_junction(c)
        c.post("/api/controller/ack", json={"junction_id": jid, "behavior": "DELAYED", "delay_ms": 100})
        r = c.post(f"/api/junctions/{jid}/commands", json={"command": "MANUAL_GREEN_REQUEST", "direction": "EW"})
        assert r.json()["state"]["command_pending"] is True
        time.sleep(0.4)
        state = c.get(f"/api/junctions/{jid}").json()
        assert state["command_pending"] is False
        assert state["actual_signals"]["EW"] == "GREEN"
        assert state["signals_diverged"] is False


def test_history_filters():
    with client() as c:
        jid = new_junction(c)
        c.post("/api/telemetry/events", json=telemetry("h-1", "truck-5", "TRUCK", "NS", "VEHICLE_ARRIVED", 1, jid))
        c.post("/api/telemetry/events", json=telemetry("h-2", "truck-5", "TRUCK", "NS", "VEHICLE_CLEARED", 2, jid))
        all_entries = c.get(f"/api/junctions/{jid}/history").json()
        assert all_entries["count"] >= 2
        arrived = c.get(f"/api/junctions/{jid}/history", params={"event_type": "TELEMETRY_ARRIVED"}).json()
        assert arrived["count"] >= 1
        assert all(e["event_type"] == "TELEMETRY_ARRIVED" for e in arrived["entries"])
        ns_only = c.get(f"/api/junctions/{jid}/history", params={"direction": "NS"}).json()
        assert all(e["direction"] in ("NS", None) for e in ns_only["entries"])


def test_unknown_junction_404():
    with client() as c:
        assert c.get("/api/junctions/nope").status_code == 404
        assert c.post("/api/junctions/nope/commands", json={"command": "RETURN_TO_AUTOMATIC"}).status_code == 404
        assert c.get("/api/junctions/nope/history").status_code == 404


def test_state_survives_restart():
    with client() as c1:
        r = c1.post("/api/junctions", json={"name": "Junction Persist"})
        jid = r.json()["junction_id"]
        c1.post("/api/telemetry/events", json=telemetry("p-1", "truck-p", "TRUCK", "NS", "VEHICLE_ARRIVED", 1, jid))
    # New client = new service process lifetime, same database file.
    with client() as c2:
        junctions = c2.get("/api/junctions").json()["junctions"]
        mine = [j for j in junctions if j["junction_id"] == jid]
        assert len(mine) == 1
        assert mine[0]["queue_counts"]["NS"] == 1
        history = c2.get(f"/api/junctions/{jid}/history").json()
        assert history["count"] >= 2  # creation + telemetry
        assert any(e["event_type"] == "TELEMETRY_ARRIVED" for e in history["entries"])
