export type Direction = "NS" | "EW";
export type SignalState = "RED" | "YELLOW" | "GREEN";
export type Mode = "AUTOMATIC" | "MANUAL" | "EMERGENCY" | "DEGRADED";
export type VehicleType =
  | "EMERGENCY"
  | "TRUCK"
  | "FORKLIFT"
  | "EMPLOYEE_VEHICLE";

export interface QueuedVehicle {
  vehicle_id: string;
  vehicle_type: VehicleType;
  wait_seconds: number;
  sequence_no: number;
}

export interface ScoreBreakdown {
  score: number;
  queue_count: number;
  max_priority: number;
  longest_wait_seconds: number;
  starvation_bonus: number;
}

export interface JunctionState {
  junction_id: string;
  name: string;
  mode: Mode;
  phase: string;
  desired_signals: Record<Direction, SignalState>;
  actual_signals: Record<Direction, SignalState>;
  signals_diverged: boolean;
  queues: Record<Direction, QueuedVehicle[]>;
  queue_counts: Record<Direction, number>;
  scores: Record<Direction, ScoreBreakdown>;
  pending_green: Direction | null;
  manual_direction: Direction | null;
  manual_until: string | null;
  controller_status: string;
  controller_behavior: string;
  command_pending: boolean;
  last_event_at: string | null;
  updated_at: string | null;
}

export interface HistoryEntry {
  id: number;
  junction_id: string;
  timestamp: string;
  event_type: string;
  direction: Direction | null;
  mode: string;
  detail: string;
  actor: string;
}
