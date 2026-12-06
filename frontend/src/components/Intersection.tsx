import type { Direction, JunctionState, SignalState } from "../types";

const LAMP_FILL: Record<SignalState, string> = {
  GREEN: "#2f9e44",
  YELLOW: "#e8a100",
  RED: "#c92a2a",
};

function Lamp({
  x,
  y,
  label,
  actual,
  desired,
}: {
  x: number;
  y: number;
  label: string;
  actual: SignalState;
  desired: SignalState;
}) {
  const diverged = actual !== desired;
  return (
    <g>
      {/* outer ring shows the DESIRED signal when it differs from actual */}
      {diverged && (
        <circle
          cx={x}
          cy={y}
          r={15}
          fill="none"
          stroke={LAMP_FILL[desired]}
          strokeWidth={2}
          strokeDasharray="4 3"
        />
      )}
      <circle cx={x} cy={y} r={11} fill={LAMP_FILL[actual]} stroke="#0b0c0d" strokeWidth={1.5} />
      <text x={x} y={y + 26} textAnchor="middle" fill="#9aa0a6" fontSize={11} fontFamily="monospace">
        {label} · {actual}
      </text>
      {diverged && (
        <text x={x} y={y - 20} textAnchor="middle" fill={LAMP_FILL[desired]} fontSize={10} fontFamily="monospace">
          DES {desired}
        </text>
      )}
    </g>
  );
}

function SignalRow({
  title,
  ns,
  ew,
}: {
  title: string;
  ns: SignalState;
  ew: SignalState;
}) {
  return (
    <div className="sig-row">
      <span className="sig-row-title">{title}</span>
      <span className="sig-cell">
        <i className="dot" style={{ background: LAMP_FILL[ns] }} />
        NS&nbsp;{ns}
      </span>
      <span className="sig-cell">
        <i className="dot" style={{ background: LAMP_FILL[ew] }} />
        EW&nbsp;{ew}
      </span>
    </div>
  );
}

export default function Intersection({ state }: { state: JunctionState }) {
  const nsCount = state.queue_counts.NS;
  const ewCount = state.queue_counts.EW;
  return (
    <section className="panel" aria-label="Live intersection">
      <div className="panel-head">
        <h2>LIVE INTERSECTION — {state.name.toUpperCase()}</h2>
        <span className={`mode-badge mode-${state.mode}`}>{state.mode}</span>
      </div>

      <svg viewBox="0 0 340 340" className="intersection" role="img" aria-label="Intersection diagram">
        {/* ground */}
        <rect x={0} y={0} width={340} height={340} fill="#17191c" />
        {/* roads: vertical NS corridor, horizontal EW corridor */}
        <rect x={140} y={0} width={60} height={340} fill="#23262b" />
        <rect x={0} y={140} width={340} height={60} fill="#23262b" />
        {/* centre lines */}
        <line x1={170} y1={8} x2={170} y2={132} stroke="#3a3f45" strokeWidth={2} strokeDasharray="10 8" />
        <line x1={170} y1={208} x2={170} y2={332} stroke="#3a3f45" strokeWidth={2} strokeDasharray="10 8" />
        <line x1={8} y1={170} x2={132} y2={170} stroke="#3a3f45" strokeWidth={2} strokeDasharray="10 8" />
        <line x1={208} y1={170} x2={332} y2={170} stroke="#3a3f45" strokeWidth={2} strokeDasharray="10 8" />
        {/* junction box */}
        <rect x={140} y={140} width={60} height={60} fill="none" stroke="#4a5058" strokeWidth={1.5} />
        <text x={170} y={174} textAnchor="middle" fill="#6b7178" fontSize={11} fontFamily="monospace">
          J-A
        </text>
        {/* signals: N top, S bottom, E right, W left */}
        <Lamp x={205} y={52} label="N" actual={state.actual_signals.NS} desired={state.desired_signals.NS} />
        <Lamp x={135} y={288} label="S" actual={state.actual_signals.NS} desired={state.desired_signals.NS} />
        <Lamp x={288} y={135} label="E" actual={state.actual_signals.EW} desired={state.desired_signals.EW} />
        <Lamp x={52} y={205} label="W" actual={state.actual_signals.EW} desired={state.desired_signals.EW} />
        {/* queue counts on the approach roads */}
        <text x={170} y={118} textAnchor="middle" fill="#d4d7db" fontSize={13} fontFamily="monospace" fontWeight={700}>
          NS QUEUE {nsCount}
        </text>
        <text x={322} y={205} textAnchor="end" fill="#d4d7db" fontSize={13} fontFamily="monospace" fontWeight={700}>
          EW QUEUE {ewCount}
        </text>
      </svg>

      <SignalRow title="DESIRED" ns={state.desired_signals.NS} ew={state.desired_signals.EW} />
      <SignalRow title="ACTUAL" ns={state.actual_signals.NS} ew={state.actual_signals.EW} />
      {state.signals_diverged && (
        <p className="diverged-note">
          Desired and actual signals differ — the controller has not applied
          the last command. Junction is DEGRADED until an ACK arrives.
        </p>
      )}

      <dl className="state-grid">
        <div>
          <dt>PHASE</dt>
          <dd className="mono">{state.phase}</dd>
        </div>
        <div>
          <dt>PENDING GREEN</dt>
          <dd className="mono">{state.pending_green ?? "—"}</dd>
        </div>
        <div>
          <dt>CONTROLLER</dt>
          <dd className="mono">
            {state.controller_status} · {state.controller_behavior}
            {state.command_pending ? " · CMD PENDING" : ""}
          </dd>
        </div>
        <div>
          <dt>MANUAL UNTIL</dt>
          <dd className="mono">
            {state.manual_until
              ? new Date(state.manual_until).toLocaleTimeString()
              : "—"}
          </dd>
        </div>
      </dl>

      <table className="score-table">
        <thead>
          <tr>
            <th>DIRECTION</th>
            <th>QUEUE</th>
            <th>MAX PRIO</th>
            <th>LONGEST WAIT</th>
            <th>STARVATION</th>
            <th>SCORE</th>
          </tr>
        </thead>
        <tbody>
          {(["NS", "EW"] as Direction[]).map((d) => (
            <tr key={d} className={state.scores[d].score > 0 ? "has-queue" : ""}>
              <td className="mono">{d}</td>
              <td className="mono">{state.scores[d].queue_count}</td>
              <td className="mono">{state.scores[d].max_priority}</td>
              <td className="mono">{state.scores[d].longest_wait_seconds}s</td>
              <td className="mono">{state.scores[d].starvation_bonus}</td>
              <td className="mono score">{state.scores[d].score}</td>
            </tr>
          ))}
        </tbody>
      </table>
      <p className="hint">
        Score = queue × 10 + max priority + wait × 0.5 + starvation bonus (50
        after 60s). Highest score wins the next green.
      </p>
    </section>
  );
}
