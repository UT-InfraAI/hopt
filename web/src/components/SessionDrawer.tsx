import { memo, useEffect, useLayoutEffect, useRef, useState } from "react";
import { useCoarseT, useSnap, useStatuses } from "../data/context";
import { useTranscript } from "../data/useSnapshot";
import { activeMinutes, formatMinutes, runningFor, spentShare, titleOf, transcriptAt, usd, visibleSelection } from "../model/derive";
import { ENTRY_NAMES } from "../model/labels";
import type { TranscriptEntry } from "../model/types";
import { useUi } from "../state/ui";
import { Chip } from "./Chip";
import { EntryIcon } from "./icons";

function Output({ entry }: { entry: TranscriptEntry }) {
  const [open, setOpen] = useState(false);
  const lines = entry.output.split("\n");
  const long = lines.length > 4 || entry.output.length > 400;
  return (
    <div className="outbox">
      <div className={`code${long && !open ? " clip" : ""}`}>
        {entry.kind === "edit"
          ? lines.map((l, i) => <span key={i} className={l.startsWith("+") ? "add" : l.startsWith("-") ? "del" : ""}>{l}{i < lines.length - 1 ? "\n" : ""}</span>)
          : entry.output}
      </div>
      {long && <button className="more" aria-expanded={open} onClick={() => setOpen(!open)}>{open ? "Show less" : lines.length > 4 ? `Show all ${lines.length} lines` : "Show all"}</button>}
    </div>
  );
}

/** A long command (a shell pipeline, a heredoc) is clamped to a few lines, with a way to read all of it. */
function Arg({ text }: { text: string }) {
  const [open, setOpen] = useState(false);
  const [clipped, setClipped] = useState(false);
  const el = useRef<HTMLSpanElement>(null);
  // Whether it is clipped depends on the width, so it is measured, and measured again when the drawer resizes.
  useLayoutEffect(() => {
    const node = el.current;
    if (!node || open) return undefined;
    const measure = (): void => setClipped(node.scrollHeight > node.clientHeight + 1);
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(node);
    return () => observer.disconnect();
  }, [open, text]);
  return (
    <span className="argbox">
      <span ref={el} className={`arg${open ? "" : " clamp"}`}>{text}</span>
      {(clipped || open) && <button className="more" aria-expanded={open} onClick={() => setOpen(!open)}>{open ? "Show less" : "Show the whole command"}</button>}
    </span>
  );
}

/** The most recent entries render first; long sessions (a 24-hour run has thousands) load earlier ones on request. */
const WINDOW = 200;

const Entry = memo(function Entry({ e, start, fresh }: { e: TranscriptEntry; start: number; fresh: boolean }) {
  // A host step is named by what it checked; its explanation reads as a note, not as something an agent said.
  const host = e.kind === "host";
  const failed = host && e.arg.endsWith("— failed");
  const title = e.kind === "final" || e.kind === "task" ? e.head : host ? e.arg.replace(/ — failed$/, "") : ENTRY_NAMES[e.kind];
  return (
    <div className={`en ${e.kind}${failed ? " failed" : ""}${fresh ? " fresh" : ""}`}>
      <span className="ic"><EntryIcon kind={failed ? "failure" : e.kind} /></span>
      <div>
        <div className="hd"><b>{title}</b>{!host && e.arg ? <Arg text={e.arg} /> : <span />}{host && e.approx ? <small /> : <small title={e.approx ? "Not recorded; estimated from the session's start and end" : undefined}>{e.approx ? "~" : ""}{formatMinutes(e.at - start)}</small>}</div>
        {e.text && <p className={host || e.kind === "task" ? "why" : undefined}>{e.text}</p>}
        {e.output && <Output entry={e} />}
        {e.usage && (
          <div className="usage"><span>{e.usage.input} in</span><span>{e.usage.output} out</span><span>{e.usage.cacheRead} cache read</span>{e.usage.costUsd !== null && <span>${e.usage.costUsd}</span>}</div>
        )}
      </div>
    </div>
  );
});

function Pending({ e }: { e: TranscriptEntry }) {
  const thinking = e.kind === "text" || e.kind === "final";
  return (
    <div className={`en pending ${e.kind}`}>
      <span className="ic"><EntryIcon kind={thinking ? "text" : e.kind} /></span>
      <div>
        <div className="hd"><b>{thinking ? "Thinking" : ENTRY_NAMES[e.kind]}</b>{e.arg ? <Arg text={e.arg} /> : <span />}<small>now</small></div>
        <div className="dots"><i /><i /><i /></div>
      </div>
    </div>
  );
}

export function SessionDrawer() {
  const snap = useSnap();
  const t = useCoarseT();
  const statuses = useStatuses();
  const { sessionId, closeSession } = useUi();
  const id = visibleSelection(statuses, sessionId);
  const s = id ? snap.sessions.find((x) => x.id === id) : undefined;
  const status = s ? statuses.get(s.id) : undefined;
  const [follow, setFollow] = useState(false);
  const [shownFrom, setShownFrom] = useState<{ id: string | null; extra: number }>({ id: null, extra: 0 });
  const scroller = useRef<HTMLDivElement>(null);
  const seen = useRef<{ id: string | null; count: number }>({ id: null, count: 0 });

  useEffect(() => { if (sessionId && !id) closeSession(); }, [sessionId, id, closeSession]);
  // A running session opens at its newest entry and follows it; a finished one opens at the top, to be read.
  const openedRunning = statuses.get(id ?? "") === "running";
  useEffect(() => { setFollow(openedRunning); if (!openedRunning && scroller.current) scroller.current.scrollTop = 0; }, [id]); // eslint-disable-line react-hooks/exhaustive-deps

  const running = status === "running";
  const { data: entries, isPending, error } = useTranscript(s?.id ?? null, running && Boolean(s?.open), s?.kind === "host");
  const view = s && entries ? transcriptAt(entries, t, running) : { shown: [], pending: null };
  const firstFresh = seen.current.id === s?.id ? seen.current.count : view.shown.length;
  useEffect(() => { seen.current = { id: s?.id ?? null, count: view.shown.length }; });
  useLayoutEffect(() => {
    const el = scroller.current;
    if (el && follow) el.scrollTop = el.scrollHeight;
  }, [follow, view.shown.length, view.pending, s?.id]);

  const open = Boolean(s && status && status !== "hidden");
  const tools = view.shown.filter((e) => !["text", "task", "final"].includes(e.kind)).length;
  const extra = shownFrom.id === s?.id ? shownFrom.extra : 0;
  // A running session shows its newest entries; a finished one reads from the start, task first.
  const fromStart = !running;
  const first = fromStart ? 0 : Math.max(0, view.shown.length - WINDOW - extra);
  const last = fromStart ? Math.min(view.shown.length, WINDOW + extra) : view.shown.length;
  return (
    <section className={`session${open ? " open" : ""}`} aria-label="Agent session" aria-hidden={!open}>
      {s && status && status !== "hidden" && <>
        <div className="sh">
          <div>
            <div className="chips"><Chip status={status} /><span className="mono">{s.id}</span></div>
            <h2 title={s.question?.title}>{titleOf(s)}</h2>
          </div>
          <button className="x" aria-label="Close session" onClick={closeSession}>✕</button>
          <div className="meta">
            {(s.kind !== "agent" || snap.run.agentModel) && <span className="model">{s.kind === "agent" ? [snap.run.agentModel, snap.run.agentRoute].filter(Boolean).join(" via ") : "Host code, no agent"}</span>}
            <span><b>{formatMinutes(running ? runningFor(s, t) : activeMinutes(s, t))}</b> {running ? "running" : "worked"}</span>
            {s.kind === "agent" && <>
              <span><b>{view.shown.filter((e) => e.usage).length}</b> steps</span>
              <span><b>{tools}</b> tool calls</span>
              <span><b>{usd(s.usageUsd * spentShare(s, t))}{s.usageUnknown ? "+" : ""}</b> usage</span>
            </>}
          </div>
        </div>
        <div className="tr" ref={scroller} onWheel={(e) => {
          const el = e.currentTarget;
          if (e.deltaY < 0 && el.scrollTop > 0) setFollow(false);
          else if (el.scrollHeight - el.scrollTop - el.clientHeight < 40) setFollow(true);
        }}>
          {isPending && <div className="empty">Loading the session…</div>}
          {error && <div className="empty">Could not load the session: {error.message}</div>}
          {first > 0 && (
            <button className="earlier" onClick={() => { setFollow(false); setShownFrom({ id: s.id, extra: extra + 500 }); }}>
              Show {Math.min(500, first).toLocaleString("en-US")} earlier of {first.toLocaleString("en-US")} hidden entries
            </button>
          )}
          {view.shown.slice(first, last).map((e, i) => <Entry key={`${s.id}-${first + i}`} e={e} start={s.start} fresh={first + i >= firstFresh} />)}
          {last < view.shown.length && (
            <button className="earlier" onClick={() => setShownFrom({ id: s.id, extra: extra + 500 })}>
              Show {Math.min(500, view.shown.length - last).toLocaleString("en-US")} more of {(view.shown.length - last).toLocaleString("en-US")} later entries
            </button>
          )}
          {view.pending && <Pending e={view.pending} />}
        </div>
        <div className="sf">
          <label><input type="checkbox" checked={follow} onChange={(e) => setFollow(e.target.checked)} />Follow new output</label>
          <span className="src">{s.kind === "agent" ? `assignments/${s.id}/events.jsonl` : `${s.attempts?.at(-1)?.folder ?? "verification"}/report.json, review/, api-ledger.jsonl`}</span>
        </div>
      </>}
    </section>
  );
}
