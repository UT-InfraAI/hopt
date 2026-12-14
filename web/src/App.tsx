import { ReactFlowProvider } from "@xyflow/react";
import { useEffect, useRef } from "react";
import { Dock } from "./components/Dock";
import { Graph } from "./components/Graph";
import { Inspector } from "./components/Inspector";
import { Peek, ViewTabs } from "./components/Phone";
import { SessionDrawer } from "./components/SessionDrawer";
import { TopBar } from "./components/TopBar";
import { SnapshotContext } from "./data/context";
import { useSnapshot } from "./data/useSnapshot";
import { runEnd } from "./model/derive";
import type { Snapshot } from "./model/types";
import { onFrame } from "./motion/frame";
import { startMotion } from "./motion/packets";
import { useClock } from "./state/clock";
import { useUi } from "./state/ui";

const TICK_MS = 80;

/** Advances the clock on animation frames; React sees a new time about twelve times a second. */
function useClockDriver(snap: Snapshot | undefined): void {
  const latest = useRef<Snapshot | undefined>(undefined);
  const started = Boolean(snap);
  // A newer snapshot only moves the live position; a replay in progress keeps going.
  useEffect(() => {
    if (!snap) return;
    const anchor = { t: snap.done ? snap.now : snap.now + (Date.now() - snap.takenAt) / 60000, at: performance.now() };
    if (latest.current) useClock.getState().retarget(anchor, runEnd(snap));
    else useClock.getState().start(anchor, runEnd(snap));
    latest.current = snap;
  }, [snap]);
  useEffect(() => {
    if (!started) return undefined;
    let last = performance.now();
    const stopClock = onFrame((now) => {
      // A tab that comes back from the background resumes its replay; it does not jump by the hidden time.
      if (now - last >= TICK_MS) { useClock.getState().frame(now, Math.min(now - last, 250)); last = now; }
    });
    const stopMotion = startMotion(() => latest.current as Snapshot);
    return () => { stopClock(); stopMotion(); };
  }, [started]);
}

/** The tab says which run and where it is, so a background tab is still informative. */
function useTitle(snap: Snapshot | undefined): void {
  const round = useClock((c) => (snap ? Math.max(0, ...snap.sessions.filter((s) => c.t >= s.start).map((s) => s.round)) : 0));
  useEffect(() => {
    if (!snap) return;
    const where = snap.done ? "finished" : round ? `round ${round}${snap.run.maxRounds ? ` of ${snap.run.maxRounds}` : ""}` : "setting up";
    document.title = `${snap.run.target || "HOpt"}, ${where} - HOpt`;
  }, [snap, round]);
}

function useTheme(): void {
  const theme = useUi((u) => u.theme);
  useEffect(() => {
    if (theme) document.documentElement.dataset.theme = theme;
    else delete document.documentElement.dataset.theme;
  }, [theme]);
}

function useKeys(): void {
  useEffect(() => {
    const onKey = (e: KeyboardEvent): void => {
      if (e.target instanceof HTMLInputElement) return;
      const ui = useUi.getState();
      if (e.key === "Escape") { if (ui.sessionId) ui.closeSession(); else ui.select(null); }
      const typing = e.target instanceof HTMLElement && e.target.closest("input, textarea, select, button, [role=button], summary");
      if (e.key === " " && !typing) { e.preventDefault(); useClock.getState().togglePlay(); }
    };
    addEventListener("keydown", onKey);
    return () => removeEventListener("keydown", onKey);
  }, []);
}

export function App() {
  const { data: snap, error } = useSnapshot();
  useClockDriver(snap);
  useTitle(snap);
  useTheme();
  useKeys();
  const paused = useClock((c) => c.mode === "replay" && !c.playing);
  const view = useUi((u) => u.view);
  // A failed refresh keeps the last snapshot on screen (the top bar says it is reconnecting); only a first load
  // that fails shows this screen.
  if (error && !snap) {
    return (
      <div className="loading"><div>
        <p>Could not load the session: {error.message}</p>
        <p className="sub">Serve a loop folder with <code className="mono">python3 -m hopt.web serve &lt;folder&gt;</code>, or open <a href="?demo">the demo run</a>.</p>
      </div></div>
    );
  }
  if (!snap) return <div className="loading">Loading the session…</div>;
  return (
    <SnapshotContext.Provider value={snap}>
      <ReactFlowProvider>
        <div className={`app${paused ? " paused" : ""}`}>
          <TopBar />
          <ViewTabs />
          <main className={`main view-${view}`}>
            <div className="stage" aria-label="Session graph">
              <Graph />
              <Peek />
              <SessionDrawer />
            </div>
            <Inspector />
          </main>
          <Dock />
        </div>
      </ReactFlowProvider>
    </SnapshotContext.Provider>
  );
}
