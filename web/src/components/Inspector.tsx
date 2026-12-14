import { Fragment, useMemo, useState, type ReactNode } from "react";
import { useCoarseT, useSnap, useStatuses } from "../data/context";
import {
  activeMinutes, cheaper, demoLine, feedAt, formatMinutes, headline, nowAt, overviewAt, runningFor, spentShare, storyOf, titleOf, totalsAt, usd,
  visibleSelection, whoAt,
  type Replication, type VerifiedItem,
} from "../model/derive";
import { ACTIVITY, HOST_STEPS, nameOf } from "../model/labels";
import type { CostSplit, EvidenceRecord, HostCheck, Question, Session, Status } from "../model/types";
import { useClock } from "../state/clock";
import { useUi } from "../state/ui";
import { Chip } from "./Chip";
import { Equalizer, RecordIcon, RoleIcon } from "./icons";

/* ---------- small pieces ---------- */

/** Long agent text, clamped to a few lines with a way to read all of it. */
function Clamp({ text, lines = 4 }: { text: string; lines?: number }) {
  const [open, setOpen] = useState(false);
  const long = text.length > lines * 55;
  return (
    <div className="clampbox">
      <p className={open || !long ? "full" : "clamp"} style={{ ["--lines" as string]: lines }}>{text}</p>
      {long && <button className="more" onClick={() => setOpen(!open)}>{open ? "Show less" : "Show more"}</button>}
    </div>
  );
}

/** A titled part of the panel; secondary parts start folded. */
function Part({ title, count, open = true, children }: { title: string; count?: number; open?: boolean; children: ReactNode }) {
  return (
    <details className="part" open={open}>
      <summary><span>{title}</span>{count !== undefined && <small>{count}</small>}</summary>
      {children}
    </details>
  );
}

function RecordRow({ r }: { r: EvidenceRecord }) {
  return <div className={`rec ${r.type}`}><RecordIcon type={r.type} /><span className="id mono">{r.id}</span><span>{r.text}</span></div>;
}

const replicationNote: Record<Replication, string> = {
  replicated: "Confirmed by a blind re-test.",
  conditional: "A blind re-test found conditions where it loses.",
  contested: "A blind re-test did not reproduce the saving.",
  inconclusive: "The blind re-test could not decide.",
  pending: "Waiting for a blind re-test.",
  running: "Being re-tested blind right now.",
  unmeasured: "Not re-tested: the API budget was spent or the run ended first.",
  done: "", failed: "The blind re-test failed to run.", verified: "", rejected: "", unchecked: "",
};

/* ---------- the run: now, results, recent ---------- */

function RunningRow({ s }: { s: Session }) {
  const t = useCoarseT();
  const snap = useSnap();
  const select = useUi((u) => u.select);
  // Only a live session reports what it is doing; the demo has scripted lines; a replayed real run shows none.
  const line = s.activity ?? (s.open ? "Working" : snap.demo ? demoLine(ACTIVITY[s.role], s, t) : "");
  return (
    <button className="runrow" onClick={() => select(s.id)}>
      <RoleIcon role={s.role} />
      <span className="rt"><b>{nameOf(s)}</b> <span className="who">{whoAt(s, t)}</span><br /><span className="rq">{titleOf(s, "running")}</span>
        {line && <><br /><span className="ra"><Equalizer />{line}</span></>}</span>
      <span className="rm">{formatMinutes(runningFor(s, t))}</span>
    </button>
  );
}

function ResultRow({ v, onSelect }: { v: VerifiedItem; onSelect: (id: string) => void }) {
  // A saving reads as settled only once a blind re-test confirmed it.
  const settled = v.replication === "replicated" && v.savingPct != null;
  return (
    <button className="cand" onClick={() => onSelect(v.hostId)}>
      <span className="ct">{headline(v.title)}</span>
      <span className={`cd${settled ? "" : " no"}`} title="Weighted input cost of the same workload, measured on the paid API">{cheaper(v.savingPct)}</span>
      <span className="cm"><Chip status={v.replication} /><span>{v.retest ? `Re-test: ${cheaper(v.retest)}.` : replicationNote[v.replication]}</span></span>
    </button>
  );
}

/** A ready change, led by the saving it measured. */
function ReadyCard({ v, onSelect }: { v: VerifiedItem; onSelect: (id: string) => void }) {
  const r = v.savingPct == null ? null : Math.round(-v.savingPct * 10) / 10;
  const label = r === null ? "no saving measured" : r > 0 ? "cheaper input" : r < 0 ? "more expensive input" : "no change in input cost";
  return (
    <button className="win" onClick={() => onSelect(v.hostId)} title="Weighted input cost of the same workload, measured on the paid API">
      <span className="wn"><b>{r === null ? "–" : `${Math.abs(r).toFixed(1)}%`}</b><small>{label}</small></span>
      <span className="wt">{headline(v.title)}</span>
      <span className="wm"><Chip status={v.replication} /><span>{v.retest != null ? `Re-test: ${cheaper(v.retest)}.` : replicationNote[v.replication]}</span></span>
    </button>
  );
}

/** The paid API spend by cause: the cap meter in the top bar counts all of it, the cards only their own share. */
function PaidBudget({ apiUsd, end }: { apiUsd: number; end: boolean }) {
  const { spend, run } = useSnap();
  const inChecks = spend?.apiInChecks ?? null;
  const late = spend?.apiLate?.usd ?? 0;
  const rows: [string, number][] = inChecks === null || !end ? [] : [
    ["Host checks and blind re-tests", inChecks],
    ["Researchers' and executors' own replays", Math.max(0, apiUsd - inChecks - late)],
    ...(late > 0.005 ? [[`After the last session (wrap-up, retries, ${formatMinutes(spend?.apiLate?.minutes ?? 0)})`, late] as [string, number]] : []),
  ];
  return (
    <Part title="Where the paid budget went" open={false}>
      <p className="sub">Every saving is measured by replaying requests on the paid API{run.apiCapUsd !== null ? `, capped at ${usd(run.apiCapUsd)}` : ""}.
        Researchers and executors replay to test ideas; the host replays each package once more to check it.</p>
      {rows.length > 0 && <dl className="facts">{rows.map(([k, v]) => <Fragment key={k}><dt>{k}</dt><dd>{usd(v)}</dd></Fragment>)}</dl>}
    </Part>
  );
}

function Overview() {
  const snap = useSnap();
  const t = useCoarseT();
  const select = useUi((u) => u.select);
  const now = nowAt(snap, t);
  const o = overviewAt(snap, t);
  const recent = feedAt(snap, t, 6);
  const ready = o.verified.filter((v) => v.replication === "replicated");
  const looking = o.verified.filter((v) => v.replication !== "replicated");
  const finished = snap.done && now.tone === "cold";
  const totals = totalsAt(snap, t);
  const atEnd = snap.done && t >= (snap.lastSessionEnd ?? 0);
  const results = (
    <>
      <h2 className="results">{ready.length ? `${ready.length} ${ready.length === 1 ? "change is" : "changes are"} ready` : "Nothing is ready yet"}</h2>
      <p className="sub">Ready means it passed the host's checks and a blind re-test on a workload its author never saw.</p>
    </>
  );
  // What the run found leads the panel as soon as anything is ready; until then, what it is doing does.
  return (
    <>
      {ready.length > 0 && <section className="wins">{results}{ready.map((v) => <ReadyCard key={v.hostId} v={v} onSelect={select} />)}</section>}
      <section className="now">
        <p className={`nowline tone-text-${now.tone}`} aria-live="polite"><i className={`tone-${now.tone}`} />{now.sentence}</p>
        <p className="phonestats">{formatMinutes(t)} · Agent usage {usd(totals.agentUsd)}{snap.spend?.agentUnknown ? "+" : ""} · Paid {usd(totals.apiUsd)}{snap.run.apiCapUsd !== null ? ` of ${usd(snap.run.apiCapUsd)}` : ""}</p>
        {finished && snap.run.why && <p className="sub">Why it stopped: {snap.run.why}</p>}
        {now.running.length > 0 && <div className="running">{now.running.map((s) => <RunningRow key={s.id} s={s} />)}</div>}
      </section>

      {ready.length === 0 && results}
      {looking.length > 0 && <Part title="Passed the checks, needs a look" count={looking.length}>{looking.map((v) => <ResultRow key={v.hostId} v={v} onSelect={select} />)}</Part>}
      {!o.verified.length && <div className="empty">Nothing has passed the host's checks yet.</div>}
      {o.rejected.length > 0 && (
        <Part title="Rejected by the checks" count={o.rejected.length} open={false}>
          {o.rejected.map((r) => (
            <button className="cand" key={r.id} onClick={() => select(r.id)}>
              <span className="ct">{headline(r.title)}</span><span className="cd no">–</span><span className="cm"><span>{headline(r.why, 120)}</span></span>
            </button>
          ))}
        </Part>
      )}
      {o.unchecked.length > 0 && (
        <Part title="Could not be checked" count={o.unchecked.length} open={false}>
          <p className="sub">The check itself failed to run (for example the paid replay errored), so these say nothing about the change.</p>
          {o.unchecked.map((r) => (
            <button className="cand" key={r.id} onClick={() => select(r.id)}>
              <span className="ct">{headline(r.title)}</span><span className="cd no">–</span><span className="cm"><span>{headline(r.why, 120)}</span></span>
            </button>
          ))}
        </Part>
      )}
      {o.stopped.length > 0 && (
        <Part title="Stopped before submitting" count={o.stopped.length} open={false}>
          {o.stopped.map((r) => (
            <button className="cand" key={r.id} onClick={() => select(r.id)}>
              <span className="ct">{headline(r.title)}</span><span className="cd no">–</span><span className="cm"><span>{headline(r.why, 120)}</span></span>
            </button>
          ))}
        </Part>
      )}
      {totals.apiUsd > 0 && <PaidBudget apiUsd={totals.apiUsd} end={atEnd} />}
      <Part title="Recent">
        {recent.map((e) => (
          <div className="ev" key={e.key}><i className={`tone-${e.tone}`} /><span>{e.text}</span><small>{formatMinutes(e.at)}</small></div>
        ))}
        {!recent.length && <div className="empty">Nothing has happened yet.</div>}
      </Part>
    </>
  );
}

/* ---------- one session ---------- */

function HostChecks({ s, status }: { s: Session; status: Status }) {
  const q = s.question;
  const checks: HostCheck[] = q?.checks ?? HOST_STEPS.map((label) => ({ label, ok: null }));
  // The host reports its steps only when it finishes, so an unfinished check shows none of them as done.
  const running = status === "running" || status === "waiting";
  return (
    <>
    {running && <p className="sub">{status === "waiting" ? "In line: the host checks one package at a time." : "The host reports its steps when it finishes."}</p>}
    <ul className="checks">
      {checks.map((c) => {
        const [cls, glyph] = running ? ["wait", "–"]
          : c.ok === true ? ["ok", "✓"] : c.ok === false ? ["no", "✕"] : ["wait", "–"];
        return <li key={c.label} className={cls}><i>{glyph}</i><span>{c.label}{!running && c.ok === false && q?.why && <small>{q.why}</small>}</span></li>;
      })}
    </ul>
    </>
  );
}

/** Weighted input cost before and after, split into cache read, write and uncached. */
function CostMix({ mix, pairs }: { mix: NonNullable<Question["mix"]>; pairs: number | null }) {
  const total = (m: CostSplit): number => m.read + m.write + m.miss;
  const width = Math.max(total(mix.before), total(mix.after));
  const bar = (m: CostSplit) => (
    <div className="mixbar" style={{ width: `${(total(m) / width) * 100}%` }}>
      <i style={{ width: `${(m.read / total(m)) * 100}%`, background: "var(--cold)" }} />
      <i style={{ width: `${(m.write / total(m)) * 100}%`, background: "var(--warm)" }} />
      <i style={{ width: `${(m.miss / total(m)) * 100}%`, background: "var(--hot)" }} />
    </div>
  );
  return (
    <>
      <p className="sub">Weighted input cost of the same workload{pairs ? ` (${pairs} paired requests)` : ""}, before is 100.</p>
      <div className="mixrow"><span>Before</span><div>{bar(mix.before)}</div><b>{total(mix.before).toFixed(0)}</b></div>
      <div className="mixrow"><span>After</span><div>{bar(mix.after)}</div><b>{total(mix.after).toFixed(0)}</b></div>
      <div className="mixkey">
        <span><i style={{ background: "var(--cold)" }} />Cache read</span><span><i style={{ background: "var(--warm)" }} />Cache write</span><span><i style={{ background: "var(--hot)" }} />Uncached</span>
      </div>
    </>
  );
}

/** What the blind re-test measured on its own workload, against what the host measured on the executor's. */
function Retest({ q }: { q: Question }) {
  const r = q.retest;
  if (!r) return null;
  const notable = r.conditions.filter((c) => Math.abs(c.savingPct) >= 1).sort((a, b) => a.savingPct - b.savingPct);
  const accepted = r.accepted !== false;
  return (
    <Part title="What the blind re-test measured">
      <p className="story">The host measured {cheaper(q.savingPct)}. The independent re-test measured {cheaper(r.savingPct)}
        {accepted ? "." : ", but its reviewer did not accept that re-test."}</p>
      {notable.length > 0 && (
        <ul className="checks">
          {notable.map((c) => (
            <li key={c.name} className={c.savingPct < 0 ? "ok" : "no"}><i>{c.savingPct < 0 ? "↓" : "↑"}</i><span>{c.name.replace(/-/g, " ")}: {cheaper(c.savingPct)}</span></li>
          ))}
        </ul>
      )}
      {r.holds && <Clamp text={accepted ? `Holds when ${r.holds}` : `Why not: ${r.holds}`} lines={3} />}
    </Part>
  );
}

const roleLine = (s: Session): string => ({
  explore: "Researcher", select: "Selector", execute: "Executor", host: "Host check, run by code", review: "Reviewer",
  replicate: "Blind re-test", synthesize: "Synthesis",
}[s.role]);

function Detail({ s, status }: { s: Session; status: Exclude<Status, "hidden"> }) {
  const snap = useSnap();
  const t = useCoarseT();
  const { select, openSession } = useUi();
  const live = useClock((c) => c.mode === "live");
  const running = status === "running";
  const part = spentShare(s, t);
  const recs = useMemo(() => new Map(snap.records.map((r) => [r.id, r])), [snap.records]);
  const rows = (ids: string[]) => ids.flatMap((id) => { const r = recs.get(id); return r ? [<RecordRow key={id} r={r} />] : []; });
  const q = s.question;
  const full = q?.title ?? "";
  // Nothing is shown before it happened: the change once its record exists, the re-test once it finished.
  const variant = q?.variantId ? recs.get(q.variantId) : undefined;
  const change = variant && variant.at <= t ? variant.text : undefined;
  const replica = s.role === "replicate" ? s : snap.sessions.find((x) => x.id === s.replicaId);
  const retested = replica?.end != null && t >= replica.end;
  const sent = snap.sessions.filter((x) => x.role === "execute" && x.round === s.round);
  const model = s.kind === "agent" ? snap.run.agentModel : snap.run.replayModels.join(", ");
  return (
    <>
      <button className="back" onClick={() => select(null)}>← All results</button>
      <div className="kicker"><Chip status={status} /><span>{s.label ?? roleLine(s)}, round {s.round}</span></div>
      <h2>{titleOf(s, status)}</h2>
      <p className="story">{storyOf(s, status, t, snap.records)}</p>
      {status !== "queued" && (
        <button className="opensess" onClick={() => openSession(s.id)}>
          {running && live ? <><Equalizer />Watch it live</> : s.kind === "host" ? "Open the check's log" : "Open the session"}
        </button>
      )}

      {full && full !== titleOf(s, status) && <Part title="What it tested"><Clamp text={full} /></Part>}
      {change && <Part title="The change"><Clamp text={change.replace(/^(Verified|Patch): /, "")} /></Part>}
      {s.role === "host" && <Part title="Checks"><HostChecks s={s} status={status} /></Part>}
      {s.role === "host" && status === "verified" && q?.mix && <Part title="Where the saving comes from"><CostMix mix={q.mix} pairs={q.pairs ?? null} /></Part>}
      {q?.retest && retested && (s.role === "host" || s.role === "replicate") && <Retest q={q} />}
      {s.attempts && s.attempts.length > 1 && (
        <Part title="Attempts" count={s.attempts.length}>
          <ul className="checks">
            {s.attempts.filter(a => a.end == null || a.end <= t).map((a, i) => {
              const word = a.status === "verified" ? "Passed" : a.status === "unchecked" ? "Could not check" : s.role === "replicate" ? "Did not settle" : "Rejected";
              return (
                <li key={`${a.variantId}-${i}`} className={a.status === "verified" ? "ok" : a.status === "unchecked" ? "run" : "no"}>
                  <i>{a.status === "verified" ? "✓" : a.status === "unchecked" ? "?" : "✕"}</i>
                  <span>Attempt {i + 1}: {word}{a.start != null && <span className="when"> at {formatMinutes(a.start)}</span>}{a.status !== "verified" && a.why && <small>{a.why}</small>}</span>
                </li>
              );
            })}
          </ul>
        </Part>
      )}
      {s.role === "select" && !running && (
        <Part title="Questions it sent" count={sent.length}>
          {sent.map((x) => (
            <button className="cand" key={x.id} onClick={() => select(x.id)}><span className="ct">{titleOf(x)}</span><span className="cd no mono">{x.question?.recordId ?? ""}</span></button>
          ))}
        </Part>
      )}
      {!running && s.produced.length > 0 && <Part title="Records it wrote" count={s.produced.length} open={false}>{rows(s.produced)}</Part>}
      {s.read.length > 0 && <Part title="What it read first" count={s.read.length} open={false}>{rows(s.read)}</Part>}

      <dl className="facts">
        <dt>Started</dt><dd>{formatMinutes(s.start)} into the run</dd>
        {status !== "queued" && <><dt>{running ? "Running for" : "Worked for"}</dt><dd>{formatMinutes(running ? runningFor(s, t) : activeMinutes(s, t))}</dd></>}
        {(s.usageUsd > 0 || s.usageUnknown) && <><dt>{s.kind === "host" ? "Reviewer usage" : "Agent usage"}</dt><dd>{usd(s.usageUsd * part)}{s.usageUnknown ? " reported, plus an unknown part" : ""}</dd></>}
        {s.apiUsd > 0 && <><dt>Paid measurement</dt><dd>{usd(s.apiUsd * part)}</dd></>}
        {model && <><dt>{s.kind === "agent" ? "Model" : "Replay models"}</dt><dd>{model}</dd></>}
        <dt>Session</dt><dd className="mono">{s.id}{q?.recordId ? `, question ${q.recordId}` : ""}</dd>
      </dl>
    </>
  );
}

export function Inspector() {
  const snap = useSnap();
  const statuses = useStatuses();
  const selectedId = useUi((u) => u.selectedId);
  const id = visibleSelection(statuses, selectedId);
  const s = id ? snap.sessions.find((x) => x.id === id) : undefined;
  const status = s ? statuses.get(s.id) : undefined;
  return (
    <aside className="inspector">
      {s && status && status !== "hidden" ? <Detail key={s.id} s={s} status={status} /> : <Overview />}
    </aside>
  );
}
