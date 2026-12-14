import { Handle, Position, type Node, type NodeProps } from "@xyflow/react";
import { memo, useEffect, useRef, useState } from "react";
import { coarse, useReady, useSessionStatus, useSnap } from "../data/context";
import { activeMinutes, demoLine, formatMinutes, isBad, isCaution, isGood, runningFor, savingText, spentShare, titleOf, usd, whoAt } from "../model/derive";
import { ACTIVITY, nameOf, STATUS_LABEL } from "../model/labels";
import type { Session, Status } from "../model/types";
import { registerCard, onFinish } from "../motion/packets";
import { useClock } from "../state/clock";
import { useUi } from "../state/ui";
import { Chip } from "./Chip";
import { Equalizer, RoleIcon } from "./icons";

export type SessionNodeType = Node<{ session: Session; compact?: boolean; narrow?: boolean }, "session">;

function overviewText(s: Session, status: Exclude<Status, "hidden">, narrow: boolean) {
  if (status === "verified") return savingText(s.question?.savingPct);
  if (status === "replicated") return narrow ? "OK" : `✓  ${savingText(s.question?.retest?.savingPct)}`;
  if (status !== "done") {
    if (narrow && status === "conditional") return "Mixed";
    if (narrow && status === "contested") return "Loss";
    if (narrow && (status === "rejected" || status === "failed")) return "×";
    return STATUS_LABEL[status];
  }
  if (s.role === "execute") return narrow ? s.who.replace("Executor ", "") : s.text;
  if (s.role === "explore") return narrow ? s.id.slice(-2) : s.who.replace(" lens", "");
  if (s.role === "select") return "Select";
  return narrow ? (s.label ? "End" : "Next") : nameOf(s);
}

const ringColor = (s: Status): string => (isBad(s) ? "var(--hot)" : isCaution(s) ? "var(--warm)" : "var(--cold)");

/** Re-renders a few times a second while running: the activity line, elapsed time and cost so far. */
function RunningInfo({ s }: { s: Session }) {
  // The same coarse time the panel uses, so the card and its row in the panel never disagree by a minute.
  const elapsed = useClock((c) => Math.floor(runningFor(s, coarse(c.t, c.end))));
  const demo = Boolean(useSnap().demo);
  // A live session shows its latest tool call, the demo its scripted lines (the panel shows the same), a replayed real run nothing.
  const scripted = useClock((c) => (demo ? demoLine(ACTIVITY[s.role], s, coarse(c.t, c.end)) : ""));
  const line = s.activity ?? (s.open ? "Working" : scripted);
  const t = useClock.getState().t;
  return (
    <>
      <div className="act">{line && <><Equalizer /><span key={line}>{line}</span></>}</div>
      <div className="foot">
        <Chip status="running" />
        <span className="dur">{formatMinutes(elapsed)}</span>
        <span className="sp">{usd((s.usageUsd + s.apiUsd) * spentShare(s, t))}{s.usageUnknown ? "+" : ""}</span>
      </div>
    </>
  );
}

function DoneFoot({ s, status }: { s: Session; status: Exclude<Status, "hidden"> }) {
  const worked = useClock((c) => Math.floor(activeMinutes(s, c.t)));
  if (status === "queued") return <div className="foot"><Chip status="queued" /></div>;
  const cost = s.usageUsd + s.apiUsd;
  return (
    <div className="foot">
      <Chip status={status} />
      <span className="dur">{formatMinutes(worked)}</span>
      {s.role === "host" && status === "verified"
        ? <span className="sp delta" title={s.question?.savingPct == null ? "Verified, but no saving was measured" : undefined}>{savingText(s.question?.savingPct)}</span>
        : <span className="sp">{cost && status !== "waiting" ? `${usd(cost)}${s.usageUnknown ? "+" : ""}` : ""}</span>}
    </div>
  );
}

function SessionCard({ data }: NodeProps<SessionNodeType>) {
  const s = data.session;
  const status = useSessionStatus(s.id);
  const selected = useUi((u) => u.selectedId === s.id);
  const ready = useReady(s.id);
  const [pings, setPings] = useState(0);
  const [fresh, setFresh] = useState(true);
  const card = useRef<HTMLDivElement>(null);
  useEffect(() => onFinish(s.id, () => setPings((n) => n + 1)), [s.id]);
  useEffect(() => { const id = setTimeout(() => setFresh(false), 500); return () => clearTimeout(id); }, []);
  const running = status === "running";
  const demo = useSnap().demo;
  const result = demo && status === s.final && (s.role === "host" || s.role === "replicate") ? s.text : null;
  useEffect(() => (running && card.current ? registerCard(s.id, card.current) : undefined), [running, s.id]);
  if (status === "hidden") return null;

  const caption = data.compact ? overviewText(s, status, !!data.narrow) : null;
  const classes = ["card", s.kind === "host" && "host", status === "queued" && "queued", running && "running", running && s.open && "open",
    isBad(status) && "bad", isGood(status) && "good", ready && "ready", selected && "sel", fresh && "enter"].filter(Boolean).join(" ");
  return (
    <div ref={card} className={classes} style={{ ["--pc" as string]: ringColor(status) }} title={caption ? titleOf(s, status) : undefined}
      role="button" tabIndex={status === "queued" ? -1 : 0} aria-label={`${nameOf(s)}, ${s.who}: ${status}`}
      onKeyDown={(e) => {
        if (status === "queued" || (e.key !== "Enter" && e.key !== " ")) return;
        e.preventDefault();
        e.stopPropagation();
        // Enter selects the card; Enter on the selected card opens its session.
        if (useUi.getState().selectedId === s.id) useUi.getState().openSession(s.id); else useUi.getState().select(s.id);
      }}>
      <Handle type="target" position={Position.Left} id="in" />
      <Handle type="source" position={Position.Right} id="out" />
      <Handle type="target" position={Position.Top} id="loop-in" />
      <Handle type="source" position={Position.Bottom} id="loop-out" />
      {caption ? <span className={`overview-label s-${status}`}>{caption}</span> : <>
        <div className="top"><RoleIcon role={s.role} /><span className="role">{nameOf(s)}</span>{status !== "queued" && <WhoAt s={s} />}
          {ready && <span className="readytag" title="Passed the host's checks and a blind re-test on a workload its author never saw">Ready</span>}</div>
        <div className="text" title={s.question?.title ?? s.text}>{result ?? titleOf(s, status)}</div>
        {running ? <RunningInfo s={s} /> : <DoneFoot s={s} status={status} />}
        {pings > 0 && <span className="ring" key={pings} />}
      </>}
    </div>
  );
}

export const SessionNode = memo(SessionCard);

/** The card's subtitle, without repeating the role ("Execute A2", not "Execute Executor A2"). */
function WhoAt({ s }: { s: Session }) {
  const who = useClock((c) => whoAt(s, c.t));
  return <span className="who" title={who}>{who.replace(/^(Executor|Investigator) /, "")}</span>;
}

export type BandNodeType = Node<{ round: number; width: number; height: number }, "band">;

function bandLabel(snap: ReturnType<typeof useSnap>, round: number, t: number): string | null {
  const started = snap.sessions.filter((s) => s.round === round && t >= s.start);
  if (!started.length) return null;
  const start = Math.min(...started.map((s) => s.start));
  const running = started.some((s) => s.end === null || t < s.end);
  const end = Math.max(...started.map((s) => Math.min(s.end ?? t, t)));
  return running ? `In progress, ${formatMinutes(t - start)}` : formatMinutes(end - start);
}

export const BandNode = memo(function BandNode({ data }: NodeProps<BandNodeType>) {
  const snap = useSnap();
  // The string only changes once a minute, so the band re-renders once a minute.
  const label = useClock((c) => bandLabel(snap, data.round, c.t));
  if (label === null) return null;
  return (
    <div className="band" style={{ width: data.width, height: data.height }}>
      <b>Round {data.round}</b>
      <small>{label}</small>
    </div>
  );
});
