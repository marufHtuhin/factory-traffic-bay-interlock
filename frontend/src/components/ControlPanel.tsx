import { useState } from "react";
import { api, newEventId, telemetryBody } from "../api";
import type { Direction, JunctionState, VehicleType } from "../types";

const VEHICLE_TYPES: { type: VehicleType; label: string }[] = [
  { type: "TRUCK", label: "Truck" },
  { type: "FORKLIFT", label: "Forklift" },
  { type: "EMPLOYEE_VEHICLE", label: "Employee" },
  { type: "EMERGENCY", label: "Emergency" },
];

const CONTROLLER_BEHAVIORS = [
  { value: "AUTO", label: "AUTO — ack at once" },
  { value: "NACK", label: "NACK — reject" },
  { value: "OFFLINE", label: "OFFLINE — no reply" },
  { value: "DELAYED", label: "DELAYED — ack after 3s" },
];

interface Props {
  state: JunctionState;
  busy: boolean;
  onAction: (fn: () => Promise<void>) => void;
  onError: (message: string) => void;
  onRefresh: () => void;
}

export default function ControlPanel({ state, busy, onAction, onError, onRefresh }: Props) {
  const [seq, setSeq] = useState(1);
  const [stressLog, setStressLog] = useState<string[]>([]);
  const [stressRunning, setStressRunning] = useState(false);

  const jid = state.junction_id;
  // A clearance is YELLOW only. From ALL_RED a manual green can be
  // granted directly (everything is already red), so it stays enabled.
  const inTransition = state.phase.endsWith("YELLOW");
  const manualDisabled =
    busy || state.mode === "EMERGENCY" || state.mode === "DEGRADED" || inTransition;

  function arrive(direction: Direction, type: VehicleType) {
    const vehicleId = `${type.toLowerCase().slice(0, 4)}-${newEventId().slice(4, 8)}`;
    onAction(async () => {
      try {
        const res = await api.sendTelemetry(
          telemetryBody(jid, vehicleId, type, direction, "VEHICLE_ARRIVED", seq),
        );
        setSeq((s) => s + 1);
        if (res.status !== "applied") {
          onError(`Arrival ${res.status}: ${vehicleId} was not queued.`);
        }
        onRefresh();
      } catch (err) {
        onError(err instanceof Error ? err.message : String(err));
      }
    });
  }

  function clearVehicle(direction: Direction, vehicleId: string, type: VehicleType) {
    onAction(async () => {
      try {
        await api.sendTelemetry(
          telemetryBody(jid, vehicleId, type, direction, "VEHICLE_CLEARED", seq),
        );
        setSeq((s) => s + 1);
        onRefresh();
      } catch (err) {
        onError(err instanceof Error ? err.message : String(err));
      }
    });
  }

  function command(command: string, direction?: Direction) {
    onAction(async () => {
      try {
        await api.sendCommand(jid, command, direction);
        onRefresh();
      } catch (err) {
        onError(err instanceof Error ? err.message : String(err));
      }
    });
  }

  function setController(behavior: string) {
    onAction(async () => {
      try {
        await api.setController(jid, behavior, behavior === "DELAYED" ? 3000 : 0);
        onRefresh();
      } catch (err) {
        onError(err instanceof Error ? err.message : String(err));
      }
    });
  }

  async function runStressTest() {
    if (stressRunning || busy) return;
    setStressRunning(true);
    setStressLog([]);
    const log = (line: string) => setStressLog((prev) => [...prev, line]);
    log("Stress test started — firing 5 events with no delay between them.");
    // Fire concurrently on purpose: the per-junction lock must serialise
    // them, and the emergency must win the next green.
    const jobs = [
      api
        .sendTelemetry(telemetryBody(jid, "truck-n1", "TRUCK", "NS", "VEHICLE_ARRIVED", seq))
        .then((r) => `1. Truck NS arrived → ${r.status}`)
        .catch((e) => `1. Truck NS failed: ${e.message}`),
      api
        .sendTelemetry(telemetryBody(jid, "truck-e1", "TRUCK", "EW", "VEHICLE_ARRIVED", seq + 1))
        .then((r) => `2. Truck EW arrived → ${r.status}`)
        .catch((e) => `2. Truck EW failed: ${e.message}`),
      api
        .sendTelemetry(telemetryBody(jid, "amb-s1", "EMERGENCY", "EW", "VEHICLE_ARRIVED", seq + 2))
        .then((r) => `3. Emergency EW arrived → ${r.status}`)
        .catch((e) => `3. Emergency EW failed: ${e.message}`),
      api
        .sendCommand(jid, "MANUAL_GREEN_REQUEST", "EW")
        .then((r) => `4. Manual green EW → ${r.status}`)
        .catch((e) => `4. Manual green EW rejected: ${e.message}`),
      api
        .sendTelemetry(telemetryBody(jid, "fork-n1", "FORKLIFT", "NS", "VEHICLE_ARRIVED", seq + 3))
        .then((r) => `5. Forklift NS arrived → ${r.status}`)
        .catch((e) => `5. Forklift NS failed: ${e.message}`),
    ];
    const results = await Promise.all(jobs);
    results.forEach(log);
    log("All 5 events settled. Check the mode badge (EMERGENCY should win) and the audit log below.");
    setSeq((s) => s + 4);
    setStressRunning(false);
    onRefresh();
  }

  return (
    <section className="panel" aria-label="Operator controls">
      <div className="panel-head">
        <h2>OPERATOR CONTROL</h2>
        <span className="mono muted">{busy ? "WORKING…" : "READY"}</span>
      </div>

      <h3>VEHICLE ARRIVAL</h3>
      {(["NS", "EW"] as Direction[]).map((direction) => (
        <div key={direction} className="control-row">
          <span className="control-label mono">{direction}</span>
          <div className="btn-group">
            {VEHICLE_TYPES.map(({ type, label }) => (
              <button
                key={type}
                disabled={busy}
                onClick={() => arrive(direction, type)}
                className={type === "EMERGENCY" ? "btn-danger" : ""}
              >
                + {label}
              </button>
            ))}
          </div>
        </div>
      ))}
      <div className="queue-list">
        {(["NS", "EW"] as Direction[]).map((direction) =>
          state.queues[direction].map((v) => (
            <span key={v.vehicle_id} className="queue-chip mono">
              {direction} · {v.vehicle_type} · {v.vehicle_id} · {v.wait_seconds}s
              <button
                title={`Clear ${v.vehicle_id}`}
                disabled={busy}
                onClick={() => clearVehicle(direction, v.vehicle_id, v.vehicle_type)}
              >
                ×
              </button>
            </span>
          )),
        )}
        {state.queue_counts.NS + state.queue_counts.EW === 0 && (
          <span className="muted">No vehicles queued. Use + Truck / + Forklift above to simulate arrivals.</span>
        )}
      </div>

      <h3>MANUAL OVERRIDE</h3>
      <div className="btn-group">
        <button disabled={manualDisabled} onClick={() => command("MANUAL_GREEN_REQUEST", "NS")}>
          Request NS green
        </button>
        <button disabled={manualDisabled} onClick={() => command("MANUAL_GREEN_REQUEST", "EW")}>
          Request EW green
        </button>
        <button
          disabled={busy || state.mode === "AUTOMATIC" || state.mode === "EMERGENCY"}
          onClick={() => command("RETURN_TO_AUTOMATIC")}
        >
          Return to automatic
        </button>
      </div>
      <p className="hint">
        Manual requests are intents, never raw signal writes. A request during
        a clearance transition or an emergency is rejected (409). Overrides
        expire after 120s and return to automatic.
      </p>

      <h3>CONTROLLER SIMULATION</h3>
      <div className="btn-group">
        {CONTROLLER_BEHAVIORS.map((b) => (
          <button
            key={b.value}
            disabled={busy}
            aria-pressed={state.controller_behavior === b.value}
            className={state.controller_behavior === b.value ? "btn-active" : ""}
            onClick={() => setController(b.value)}
          >
            {b.label}
          </button>
        ))}
      </div>
      <p className="hint">
        Current behaviour: <span className="mono">{state.controller_behavior}</span>. NACK or
        OFFLINE makes desired and actual signals diverge and puts the junction
        in DEGRADED; switching back to AUTO and returning to automatic
        re-syncs it.
      </p>

      <h3>CONCURRENT STRESS TEST</h3>
      <button
        className="btn-wide"
        disabled={stressRunning || busy}
        onClick={runStressTest}
      >
        {stressRunning ? "Running…" : "Run concurrent stress test"}
      </button>
      {stressLog.length > 0 && (
        <ol className="stress-log mono">
          {stressLog.map((line, i) => (
            <li key={i}>{line}</li>
          ))}
        </ol>
      )}
    </section>
  );
}
