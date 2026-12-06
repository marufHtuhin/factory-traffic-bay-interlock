import type { HistoryEntry, JunctionState, VehicleType } from "./types";

const API_BASE =
  import.meta.env.VITE_API_URL ?? "http://localhost:8000";

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await fetch(`${API_BASE}${path}`, {
      headers: { "Content-Type": "application/json" },
      ...init,
    });
  } catch {
    throw new Error("Backend unreachable — is the API server running on port 8000?");
  }
  if (!res.ok) {
    let detail = `Request failed (${res.status})`;
    try {
      const body = await res.json();
      if (typeof body?.detail === "string") detail = body.detail;
    } catch {
      /* keep the default */
    }
    throw new Error(detail);
  }
  return res.json() as Promise<T>;
}

export const api = {
  health: () => request<{ status: string }>("/api/health"),
  listJunctions: () =>
    request<{ junctions: JunctionState[] }>("/api/junctions"),
  getJunction: (id: string) => request<JunctionState>(`/api/junctions/${id}`),
  createJunction: (name: string) =>
    request<JunctionState>("/api/junctions", {
      method: "POST",
      body: JSON.stringify({ name }),
    }),
  getHistory: (
    id: string,
    filters: { event_type?: string; direction?: string; mode?: string },
  ) => {
    const params = new URLSearchParams({ limit: "100" });
    if (filters.event_type) params.set("event_type", filters.event_type);
    if (filters.direction) params.set("direction", filters.direction);
    if (filters.mode) params.set("mode", filters.mode);
    return request<{ entries: HistoryEntry[]; count: number }>(
      `/api/junctions/${id}/history?${params}`,
    );
  },
  sendTelemetry: (body: Record<string, unknown>) =>
    request<{ status: string; state: JunctionState }>("/api/telemetry/events", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  sendCommand: (id: string, command: string, direction?: string) =>
    request<{ status: string; state: JunctionState }>(
      `/api/junctions/${id}/commands`,
      {
        method: "POST",
        body: JSON.stringify({ command, direction: direction ?? null }),
      },
    ),
  setController: (junctionId: string, behavior: string, delayMs = 0) =>
    request<{ state: JunctionState }>("/api/controller/ack", {
      method: "POST",
      body: JSON.stringify({
        junction_id: junctionId,
        behavior,
        delay_ms: delayMs,
      }),
    }),
};

export function newEventId(): string {
  return `evt-${crypto.randomUUID().slice(0, 8)}`;
}

export function telemetryBody(
  junctionId: string,
  vehicleId: string,
  vehicleType: VehicleType,
  direction: "NS" | "EW",
  eventType: "VEHICLE_ARRIVED" | "VEHICLE_CLEARED",
  sequenceNo: number,
) {
  return {
    event_id: newEventId(),
    vehicle_id: vehicleId,
    vehicle_type: vehicleType,
    direction,
    event_type: eventType,
    sequence_no: sequenceNo,
    timestamp: new Date().toISOString(),
    junction_id: junctionId,
  };
}
