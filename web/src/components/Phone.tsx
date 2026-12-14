import { useCoarseT, useSnap, useStatuses } from "../data/context";
import { titleOf, visibleSelection, whoAt } from "../model/derive";
import { nameOf } from "../model/labels";
import { useClock } from "../state/clock";
import { useUi } from "../state/ui";
import { Chip } from "./Chip";
import { Equalizer, RoleIcon } from "./icons";

/* Phone-only parts. They are always rendered and hidden by CSS on wider windows, so no code reads the window size. */

/** Graph or details: on a phone the two take turns on screen. */
export function ViewTabs() {
  const view = useUi((u) => u.view);
  const setView = useUi((u) => u.setView);
  return (
    <nav className="viewtabs" aria-label="Show">
      <button aria-pressed={view === "graph"} onClick={() => setView("graph")}>Graph</button>
      <button aria-pressed={view === "details"} onClick={() => setView("details")}>Details</button>
    </nav>
  );
}

/** The tapped card, summed up at the bottom of the graph with a way to its details and its transcript. */
export function Peek() {
  const snap = useSnap();
  const statuses = useStatuses();
  const t = useCoarseT();
  const selectedId = useUi((u) => u.selectedId);
  const { select, openSession, setView } = useUi.getState();
  const live = useClock((c) => c.mode === "live");
  const id = visibleSelection(statuses, selectedId);
  const s = id ? snap.sessions.find((x) => x.id === id) : undefined;
  const status = s ? statuses.get(s.id) : undefined;
  if (!s || !status || status === "hidden") return null;
  return (
    <section className="peek" aria-label="Selected session">
      <div className="pk-head">
        <RoleIcon role={s.role} /><b>{nameOf(s)}</b><span className="who">{whoAt(s, t)}</span><Chip status={status} />
        <button className="pk-x" aria-label="Clear selection" onClick={() => select(null)}>✕</button>
      </div>
      <p className="pk-title">{titleOf(s, status)}</p>
      <div className="pk-actions">
        <button onClick={() => setView("details")}>Details</button>
        {status !== "queued" && (
          <button className="primary" onClick={() => openSession(s.id)}>
            {status === "running" && live ? <><Equalizer />Watch live</> : s.kind === "host" ? "Check's log" : "Transcript"}
          </button>
        )}
      </div>
    </section>
  );
}
