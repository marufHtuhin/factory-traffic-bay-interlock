import { useEffect, useState } from "react";
import { api } from "../api";
import type { HistoryEntry } from "../types";

const EVENT_TYPES = [
  "TELEMETRY_ARRIVED",
  "TELEMETRY_CLEARED",
  "TELEMETRY_DUPLICATE",
  "TELEMETRY_STALE",
  "COMMAND",
  "TRANSITION",
  "MODE_CHANGE",
  "CONTROLLER",
  "RECOVERY",
  "SYSTEM",
  "JUNCTION_CREATED",
];

const MODES = ["AUTOMATIC", "MANUAL", "EMERGENCY", "DEGRADED"];

function fmtTime(iso: string): string {
  const d = new Date(iso);
  return d.toLocaleTimeString("en-GB", { hour12: false });
}

export default function History({
  junctionId,
  refreshKey,
}: {
  junctionId: string;
  refreshKey: number;
}) {
  const [entries, setEntries] = useState<HistoryEntry[]>([]);
  const [eventType, setEventType] = useState("");
  const [direction, setDirection] = useState("");
  const [mode, setMode] = useState("");
  const [error, setError] = useState("");

  useEffect(() => {
    let cancelled = false;
    api
      .getHistory(junctionId, {
        event_type: eventType || undefined,
        direction: direction || undefined,
        mode: mode || undefined,
      })
      .then((res) => {
        if (!cancelled) {
          setEntries(res.entries);
          setError("");
        }
      })
      .catch((err) => {
        if (!cancelled) setError(err instanceof Error ? err.message : String(err));
      });
    return () => {
      cancelled = true;
    };
  }, [junctionId, eventType, direction, mode, refreshKey]);

  return (
    <section className="panel" aria-label="Audit and event history">
      <div className="panel-head">
        <h2>AUDIT &amp; EVENT HISTORY</h2>
        <span className="mono muted">{entries.length} entries</span>
      </div>
      <div className="filters">
        <label>
          Event type
          <select value={eventType} onChange={(e) => setEventType(e.target.value)}>
            <option value="">All</option>
            {EVENT_TYPES.map((t) => (
              <option key={t} value={t}>
                {t}
              </option>
            ))}
          </select>
        </label>
        <label>
          Direction
          <select value={direction} onChange={(e) => setDirection(e.target.value)}>
            <option value="">All</option>
            <option value="NS">NS</option>
            <option value="EW">EW</option>
          </select>
        </label>
        <label>
          Mode
          <select value={mode} onChange={(e) => setMode(e.target.value)}>
            <option value="">All</option>
            {MODES.map((m) => (
              <option key={m} value={m}>
                {m}
              </option>
            ))}
          </select>
        </label>
        <span className="hint">Append-only log — entries are never edited or deleted.</span>
      </div>
      {error && <p className="error-inline">{error}</p>}
      <div className="table-wrap">
        <table className="history-table">
          <thead>
            <tr>
              <th>#</th>
              <th>TIME</th>
              <th>EVENT</th>
              <th>DIR</th>
              <th>MODE</th>
              <th>DETAIL</th>
            </tr>
          </thead>
          <tbody>
            {entries.map((e) => (
              <tr key={e.id}>
                <td className="mono">{e.id}</td>
                <td className="mono">{fmtTime(e.timestamp)}</td>
                <td className="mono">{e.event_type}</td>
                <td className="mono">{e.direction ?? "—"}</td>
                <td className="mono">{e.mode}</td>
                <td>{e.detail}</td>
              </tr>
            ))}
            {entries.length === 0 && (
              <tr>
                <td colSpan={6} className="muted">
                  No entries match these filters.
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
    </section>
  );
}
