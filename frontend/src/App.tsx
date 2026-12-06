import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api";
import type { JunctionState } from "./types";
import ControlPanel from "./components/ControlPanel";
import History from "./components/History";
import Intersection from "./components/Intersection";

const POLL_MS = 2000;

export default function App() {
  const [junctions, setJunctions] = useState<JunctionState[]>([]);
  const [selectedId, setSelectedId] = useState<string>("");
  const [state, setState] = useState<JunctionState | null>(null);
  const [loading, setLoading] = useState(true);
  const [offline, setOffline] = useState(false);
  const [banner, setBanner] = useState("");
  const [busy, setBusy] = useState(false);
  const [refreshKey, setRefreshKey] = useState(0);
  const [newName, setNewName] = useState("");
  const [clock, setClock] = useState(new Date());
  const selectedRef = useRef(selectedId);
  selectedRef.current = selectedId;

  const refresh = useCallback(async () => {
    try {
      const list = await api.listJunctions();
      setJunctions(list.junctions);
      setOffline(false);
      const id = selectedRef.current || list.junctions[0]?.junction_id;
      if (id) {
        if (!selectedRef.current) setSelectedId(id);
        const current = await api.getJunction(id);
        setState(current);
      }
    } catch {
      setOffline(true);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    refresh();
    const timer = setInterval(() => {
      refresh();
      setRefreshKey((k) => k + 1);
    }, POLL_MS);
    return () => clearInterval(timer);
  }, [refresh]);

  useEffect(() => {
    const timer = setInterval(() => setClock(new Date()), 1000);
    return () => clearInterval(timer);
  }, []);

  const runAction = useCallback(async (fn: () => Promise<void>) => {
    setBusy(true);
    try {
      await fn();
    } finally {
      setBusy(false);
    }
  }, []);

  async function createJunction() {
    const name = newName.trim();
    if (!name) return;
    setBusy(true);
    try {
      const created = await api.createJunction(name);
      setNewName("");
      setSelectedId(created.junction_id);
      await refresh();
    } catch (err) {
      setBanner(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="app">
      <header className="topbar">
        <div className="brand">
          <span className="brand-mark">FT</span>
          <div>
            <h1>FACTORY TRAFFIC &amp; BAY INTERLOCK</h1>
            <span className="subtitle">Operator console — Junction control, telemetry &amp; audit</span>
          </div>
        </div>
        <div className="topbar-right mono">
          <span>{clock.toLocaleTimeString("en-GB", { hour12: false })}</span>
          <span className={offline ? "status-offline" : "status-online"}>
            {offline ? "● BACKEND OFFLINE" : "● BACKEND ONLINE"}
          </span>
        </div>
      </header>

      {offline && (
        <div className="error-banner" role="alert">
          Backend unreachable — showing the last known state. The console keeps
          retrying every 2 seconds; check that the API server is running on
          port 8000.
        </div>
      )}
      {banner && (
        <div className="error-banner" role="alert">
          {banner}
          <button onClick={() => setBanner("")} aria-label="Dismiss">
            ×
          </button>
        </div>
      )}

      <nav className="junction-bar" aria-label="Junctions">
        <span className="junction-label">JUNCTION</span>
        {junctions.map((j) => (
          <button
            key={j.junction_id}
            aria-pressed={j.junction_id === selectedId}
            className={j.junction_id === selectedId ? "btn-active" : ""}
            onClick={() => {
              setSelectedId(j.junction_id);
              refresh();
            }}
          >
            {j.name}
            <span className="mono muted"> · {j.mode}</span>
          </button>
        ))}
        <span className="new-junction">
          <input
            value={newName}
            onChange={(e) => setNewName(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") createJunction();
            }}
            placeholder="New junction name, e.g. Junction B"
            aria-label="New junction name"
          />
          <button disabled={busy || !newName.trim()} onClick={createJunction}>
            + Create
          </button>
        </span>
      </nav>

      {loading && <p className="loading">Loading junction state…</p>}
      {!loading && state && (
        <main className="grid">
          <Intersection state={state} />
          <ControlPanel
            state={state}
            busy={busy}
            onAction={runAction}
            onError={setBanner}
            onRefresh={refresh}
          />
          <div className="full-width">
            <History junctionId={state.junction_id} refreshKey={refreshKey} />
          </div>
        </main>
      )}
      {!loading && !state && !offline && (
        <p className="loading">No junctions yet — create one above.</p>
      )}

      <footer className="footer mono">
        Polling every 2s · Signals are simulation fixtures for the assessment
        environment · API docs at /docs
      </footer>
    </div>
  );
}
