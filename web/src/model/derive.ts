import { STATUS_LABEL } from "./labels";
import type { Final, Role, Session, Snapshot, Status, TranscriptEntry } from "./types";

const BAD: readonly Status[] = ["failed", "rejected", "contested"];
const CAUTION: readonly Status[] = ["conditional", "inconclusive", "pending", "unchecked", "unmeasured"];
export const isBad = (s: Status): boolean => BAD.includes(s);
export const isCaution = (s: Status): boolean => CAUTION.includes(s);
export const isGood = (s: Status): boolean => s === "verified" || s === "replicated";

export type Tone = "cold" | "warm" | "hot";
export const toneOf = (s: Status): Tone => (isBad(s) ? "hot" : isCaution(s) || s === "running" || s === "waiting" ? "warm" : "cold");

const timedAttempts = (s: Session): { start: number; end: number | null }[] =>
  (s.attempts ?? []).flatMap((a) => (a.start == null ? [] : [{ start: a.start, end: a.end ?? null }]));

/** The attempt under way at t, for sessions whose attempts are timed (host checks, re-tests). */
export function attemptAt(s: Session, t: number): { start: number; end: number | null } | null {
  return timedAttempts(s).find((a) => t >= a.start && (a.end === null || t < a.end)) ?? null;
}

/** Status before queued ghosts: hidden until it starts, running until it ends (in line between attempts), then its outcome. */
export function rawStatus(s: Session, t: number): Status {
  if (t < s.start) return "hidden";
  if (s.end === null || t < s.end) return timedAttempts(s).length && !attemptAt(s, t) ? "waiting" : "running";
  return s.final;
}

/** Minutes a session actually worked by t: the sum of its attempts when they are timed, not the gaps between them. */
export function activeMinutes(s: Session, t: number): number {
  const limit = Math.min(t, s.end ?? t);
  const attempts = timedAttempts(s);
  if (!attempts.length) return Math.max(0, limit - s.start);
  return attempts.reduce((sum, a) => sum + Math.max(0, Math.min(limit, a.end ?? limit) - a.start), 0);
}

/** Minutes into the attempt under way (or the session, when attempts are not timed). */
export const runningFor = (s: Session, t: number): number => t - (attemptAt(s, t)?.start ?? s.start);

/** Every session's status at t. A not-yet-started session whose predecessor has started shows as queued. */
export function statusesAt(snap: Snapshot, t: number): Map<string, Status> {
  const byId = new Map(snap.sessions.map((s) => [s.id, s]));
  const out = new Map(snap.sessions.map((s) => [s.id, rawStatus(s, t)]));
  for (const e of snap.edges) {
    const a = byId.get(e.source);
    if (a && rawStatus(a, t) !== "hidden" && out.get(e.target) === "hidden") out.set(e.target, "queued");
  }
  return out;
}

export interface SessionIndex { byId: Map<string, Session>; preds: Map<string, Session[]> }

const indexes = new WeakMap<Snapshot, SessionIndex>();

export function indexOf(snap: Snapshot): SessionIndex {
  const hit = indexes.get(snap);
  if (hit) return hit;
  const byId = new Map(snap.sessions.map((s) => [s.id, s]));
  const preds = new Map<string, Session[]>();
  for (const e of snap.edges) {
    const a = byId.get(e.source);
    if (a) preds.set(e.target, [...(preds.get(e.target) ?? []), a]);
  }
  const index = { byId, preds };
  indexes.set(snap, index);
  return index;
}

/** One session's status at t, the same as statusesAt but without computing every other session. */
export function statusOf(index: SessionIndex, id: string, t: number): Status {
  const s = index.byId.get(id);
  if (!s) return "hidden";
  const raw = rawStatus(s, t);
  if (raw !== "hidden") return raw;
  return (index.preds.get(id) ?? []).some((p) => rawStatus(p, t) !== "hidden") ? "queued" : "hidden";
}

/** How far a session is, or null when its end is not known yet. */
export const progress = (s: Session, t: number): number | null =>
  s.end === null ? null : Math.min(1, Math.max(0, (t - s.start) / (s.end - s.start)));

/** Share of a session's cost spent by t: scripted sessions accrue it, open ones already report what they spent. */
export function spentShare(s: Session, t: number): number {
  if (s.attempts?.length && s.end !== null) {
    const total = activeMinutes(s, s.end);
    if (total > 0) return activeMinutes(s, t) / total;
  }
  return progress(s, t) ?? 1;
}

const finished = (s: Session, t: number): boolean => s.end !== null && t >= s.end;
const working = (s: Session, t: number): boolean => rawStatus(s, t) === "running";

/* ---------- layout ---------- */

/** The first loop design reviewed with an agent where the current one replicates; both use the fifth column. */
export const COLUMNS: Record<Role, number> = { explore: 0, select: 1, execute: 2, host: 3, review: 4, replicate: 4, synthesize: 5 };
export const LAYOUT = { colW: 208, rowH: 140, gutter: 32, bandPad: 72, top: 64, nodeW: 190, nodeH: 112, headerH: 56, minRows: 3 } as const;
export const columnX = (role: Role): number => LAYOUT.gutter + COLUMNS[role] * LAYOUT.colW;

export interface Layout {
  rounds: number[];
  bandTop(round: number): number;
  bandHeight(round: number): number;
  position(s: Session): { x: number; y: number };
  /** y of the horizontal run of the loop edge from round r's synthesis into round r + 1's selector. */
  loopY(round: number): number;
  world: { width: number; height: number };
}

const layouts = new WeakMap<Snapshot, Layout>();

/** Rounds stack vertically; each band is as tall as its most crowded column (explore.sessions and explore.executors are configurable). */
export function layoutOf(snap: Snapshot): Layout {
  const hit = layouts.get(snap);
  if (hit) return hit;
  const rounds = [...new Set(snap.sessions.map((s) => s.round))].sort((a, b) => a - b);
  const rows = new Map(rounds.map((r) => [r, Math.max(snap.demo ? 1 : LAYOUT.minRows, ...snap.sessions.filter((s) => s.round === r).map((s) => s.row + 1))]));
  const tops = new Map<number, number>();
  let y = LAYOUT.top;
  for (const r of rounds) { tops.set(r, y); y += (rows.get(r) ?? LAYOUT.minRows) * LAYOUT.rowH + LAYOUT.bandPad; }
  const bandTop = (r: number): number => tops.get(r) ?? y;
  const bandHeight = (r: number): number => (rows.get(r) ?? LAYOUT.minRows) * LAYOUT.rowH + LAYOUT.bandPad;
  const layout: Layout = {
    rounds, bandTop, bandHeight,
    position: (s) => ({ x: columnX(s.role), y: bandTop(s.round) + LAYOUT.headerH + s.row * LAYOUT.rowH }),
    loopY: (r) => bandTop(r) + bandHeight(r) + 28,
    world: { width: LAYOUT.gutter + 6 * LAYOUT.colW, height: y + 80 },
  };
  layouts.set(snap, layout);
  return layout;
}

/* ---------- run summary ---------- */

export interface Totals {
  round: number;
  running: number;
  agentUsd: number;
  apiUsd: number;
}

/** The value of a cumulative series at t: the last point at or before t. */
export function spentAt(series: [number, number][], t: number): number {
  let value = 0;
  for (const [at, total] of series) {
    if (at > t) break;
    value = total;
  }
  return value;
}

export function totalsAt(snap: Snapshot, t: number): Totals {
  const started = snap.sessions.filter((s) => t >= s.start);
  const part = (s: Session): number => spentShare(s, t);
  const spend = snap.spend;
  return {
    round: Math.max(1, ...started.map((s) => s.round)),
    running: started.filter((s) => working(s, t)).length,
    agentUsd: spend ? spentAt(spend.agent, t) + started.filter((s) => s.end === null).reduce((a, s) => a + s.usageUsd, 0)
      : started.reduce((a, s) => a + s.usageUsd * part(s), 0),
    apiUsd: spend?.api ? spentAt(spend.api, t) : started.reduce((a, s) => a + s.apiUsd * part(s), 0),
  };
}

export const roundStarts = (snap: Snapshot): { round: number; start: number }[] =>
  [...new Set(snap.sessions.map((s) => s.round))].sort((a, b) => a - b)
    .map((round) => ({ round, start: Math.min(...snap.sessions.filter((s) => s.round === round).map((s) => s.start)) }));

/** The last moment the run reaches: Infinity while it is still going. A finished run ends with its last session. */
export const runEnd = (snap: Snapshot): number => {
  if (!snap.done && snap.sessions.some((s) => s.open)) return Infinity;
  const last = Math.max(0, ...snap.sessions.map((s) => s.end ?? snap.now));
  return snap.done && snap.sessions.length ? (snap.lastSessionEnd ?? last) : Math.max(snap.now, last);
};

/* ---------- results ---------- */

export type Replication = "pending" | "running" | Final;

const replicaOf = (snap: Snapshot, h: Session): Session | undefined =>
  snap.sessions.find((s) => s.id === (h.replicaId ?? h.id.replace("-verify-", "-replicate-")));

export interface VerifiedItem { hostId: string; title: string; savingPct: number | null; replication: Replication; retest: number | null }
export interface RejectedItem { id: string; title: string; why: string }
export interface Overview { ready: number; verified: VerifiedItem[]; rejected: RejectedItem[]; unchecked: RejectedItem[]; stopped: RejectedItem[] }

export function overviewAt(snap: Snapshot, t: number): Overview {
  const hosts = snap.sessions.filter((s) => s.role === "host" && finished(s, t));
  const verified = hosts.filter((h) => h.final === "verified").map((h): VerifiedItem => {
    const rep = replicaOf(snap, h);
    const replication: Replication = !rep || t < rep.start ? (snap.done ? "unmeasured" : "pending") : !finished(rep, t) ? "running" : rep.final;
    const r = h.question?.retest;
    const retest = rep && finished(rep, t) && r && r.accepted !== false ? r.savingPct : null;
    return { hostId: h.id, title: h.question?.title ?? h.text, savingPct: h.question?.savingPct ?? null, replication, retest };
  });
  const item = (h: Session): RejectedItem => ({ id: h.id, title: h.question?.title ?? h.text, why: h.question?.why ?? "" });
  const rejected = hosts.filter((h) => h.final === "rejected").map(item);
  const unchecked = hosts.filter((h) => h.final === "unchecked").map(item);
  const stopped = snap.sessions.filter((s) => s.role === "execute" && s.final === "failed" && finished(s, t)).map(item);
  return { ready: verified.filter((v) => v.replication === "replicated").length, verified, rejected, unchecked, stopped };
}

/** The sessions of every row that is ready at t: its executor, its host check and its blind re-test. */
export function readyAt(snap: Snapshot, t: number): Set<string> {
  const ids = new Set<string>();
  for (const v of overviewAt(snap, t).verified) {
    if (v.replication !== "replicated") continue;
    const host = snap.sessions.find((s) => s.id === v.hostId);
    ids.add(v.hostId).add(v.hostId.replace("-verify-", "-execute-"));
    if (host) ids.add(host.replicaId ?? host.id.replace("-verify-", "-replicate-"));
  }
  return ids;
}

/* ---------- happening now ---------- */

export interface FeedEvent { key: string; at: number; text: string; tone: Tone }

function endText(s: Session): string {
  if (s.label === "Submit") return s.text;
  const title = headline(s.question?.title ?? "", 70);
  switch (s.role) {
    case "explore": return `A researcher (${s.who}) reported ${s.produced.length} ${s.produced.length === 1 ? "record" : "records"}`;
    case "select": return sentCount(s) ? `The selector sent ${plural(sentCount(s)!, "question")} to the executors` : s.text;
    case "execute": return s.final === "failed" ? `${s.who} stopped: ${title}` : `${s.who} submitted a patch: ${title}`;
    case "host": return s.final === "verified"
      ? (s.question?.savingPct == null ? `Passed the checks, no saving measured: ${title}` : `Passed the checks, ${cheaper(s.question.savingPct)}: ${title}`)
      : s.final === "unchecked" ? `Could not be checked: ${title}` : `Rejected: ${title}`;
    case "replicate": return `Replication ${STATUS_LABEL[s.final].toLowerCase()}: ${title}`;
    case "review": return `Review finished: ${title || s.who}`;
    case "synthesize": return s.activityLog ? s.text : "Synthesis opened the next questions";
  }
}

export function feedAt(snap: Snapshot, t: number, limit = 5): FeedEvent[] {
  const events: FeedEvent[] = [];
  for (const s of snap.sessions) {
    if (t >= s.start) {
      const who = s.role === "replicate" ? "Replication" : s.role === "host" ? "Host check" : s.who;
      events.push({ key: `${s.id}:start`, at: s.start, tone: "warm",
        text: s.question ? `${who} started: ${headline(s.question.title, 70)}` : s.role === "explore" ? `A researcher (${s.who}) started exploring`
        : s.role === "select" ? "The selector started choosing questions" : s.label === "Submit" ? "Preparing the submission" : "Synthesis started" });
    }
    if (s.end !== null && t >= s.end) events.push({ key: `${s.id}:end`, at: s.end, tone: toneOf(s.final), text: endText(s) });
  }
  return events.sort((a, b) => b.at - a.at || (a.key < b.key ? 1 : -1)).slice(0, limit);
}

/* ---------- session transcript ---------- */

export interface TranscriptView { shown: TranscriptEntry[]; pending: TranscriptEntry | null }

export function transcriptAt(entries: TranscriptEntry[], t: number, running: boolean): TranscriptView {
  const shown = entries.filter((e) => e.at <= t);
  const next = entries.find((e) => e.at > t) ?? null;
  return { shown, pending: running ? next : null };
}

/** A selection that is not visible at t (the user scrubbed back past it) is dropped. */
export function visibleSelection(statuses: Map<string, Status>, id: string | null): string | null {
  if (!id) return null;
  const s = statuses.get(id);
  return s && s !== "hidden" && s !== "queued" ? id : null;
}

/* ---------- formatting ---------- */

export function formatMinutes(m: number): string {
  if (m > 0 && m < 1) return "<1m";
  const v = Math.max(0, m);
  const h = Math.floor(v / 60);
  const mm = Math.floor(v % 60);
  return h ? `${h}h ${String(mm).padStart(2, "0")}m` : `${mm}m`;
}

const money = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });
export const usd = (v: number): string => money.format(v);

/** A saving in words: "22.8% cheaper input", or "no saving measured". */
export function cheaper(v: number | null | undefined): string {
  if (v == null || Number.isNaN(v)) return "no saving measured";
  const r = Math.round(-v * 10) / 10;
  return r > 0 ? `${r.toFixed(1)}% cheaper input` : r < 0 ? `${(-r).toFixed(1)}% more expensive input` : "no change in input cost";
}

/** A measured saving as shown: one decimal, no "-0.0", and a dash when nothing was measured. */
export function savingText(v: number | null | undefined): string {
  if (v == null || Number.isNaN(v)) return "—";
  const r = Math.round(v * 10) / 10;
  return `${(r === 0 ? 0 : r).toFixed(1)}%`;
}

/* ---------- plain-language titles and summaries ---------- */

const CLAUSE_BREAKS = [", ", " (", " so ", " instead of ", " because ", " while ", " which ", " and then "];

/**
 * A short title from an agent's summary: its first sentence, its lead before "X for: Y", and failing that the
 * first clause, cut at a word under `max` characters. The full summary is shown separately.
 */
export function headline(text: string, max = 90): string {
  let s = text.trim().replace(/\s+/g, " ");
  const end = [". ", "; ", " — ", " - "].map((b) => s.indexOf(b)).filter((i) => i > 15);
  if (end.length) s = s.slice(0, Math.min(...end));
  const lead = s.match(/^(.{12,70}?) for: /);
  if (lead?.[1] && s.length > max) s = lead[1];
  if (s.length > max) {
    const cut = CLAUSE_BREAKS.map((b) => s.indexOf(b)).filter((i) => i > 25 && i <= max);
    if (cut.length) s = s.slice(0, Math.min(...cut));
  }
  if (s.length > max) s = `${s.slice(0, s.lastIndexOf(" ", max - 1) > 40 ? s.lastIndexOf(" ", max - 1) : max - 1)}…`;
  return s.replace(/[.,;:]$/, "");
}

const ago = (m: number): string => formatMinutes(m);

/** One sentence on what a session did or is doing, for someone watching rather than debugging. */
export function storyOf(s: Session, status: Status, t: number, records: Snapshot["records"]): string {
  const q = s.question;
  const nRecords = s.produced.length;
  if (status === "queued") return "Waiting for the step before it to finish.";
  if (s.label === "Submit") return status === "running" ? "Collecting verified changes." : s.text;
  if (status === "waiting") return `In line for the host: it checks one package at a time. ${formatMinutes(activeMinutes(s, t))} of work so far.`;
  if (status === "running") {
    const so = `${ago(t - s.start)} so far`;
    switch (s.role) {
      case "explore": return `Exploring the code with the ${s.who}, ${so}.`;
      case "select": return "Choosing which open questions the executors test next.";
      case "execute": return `Reproducing the problem and building a fix, ${so}.`;
      case "host": return "Checking the package with code: a clean rebuild, a paid replay, then an independent review.";
      case "review": return "Reviewing the fix and its evidence.";
      case "replicate": return `Re-testing the fix on a workload its author never saw, ${so}.`;
      case "synthesize": return "Connecting this round's evidence into the next questions.";
    }
  }
  const failedCheck = q?.checks?.find((c) => c.ok === false)?.label;
  switch (s.role) {
    case "explore": return `Reported ${nRecords} ${nRecords === 1 ? "record" : "records"} from the ${s.who}.`;
    case "select": return sentCount(s) ? `Sent ${plural(sentCount(s) ?? 0, "question")} to the executors.` : "Chose the questions for the executors.";
    case "execute": return status === "failed"
      ? `Stopped before submitting${q?.why ? `: ${q.why}` : "."}`
      : records.some((r) => r.by === s.id && r.type === "variant") || q?.variantId ? "Submitted a patch with paired request captures." : "Finished without a patch.";
    case "host": return status === "verified"
      ? q?.savingPct == null ? "Passed every check, but no saving was measured." : `Passed every check: the change cuts weighted input cost by ${savingText(-q.savingPct)}.`
      : status === "unchecked" ? `Could not be checked${failedCheck ? ` at "${failedCheck}"` : ""}, so this says nothing about the change itself${q?.why ? `: ${headline(q.why, 140)}` : "."}`
      : `Rejected${failedCheck ? ` at "${failedCheck}"` : ""}${q?.why ? `: ${headline(q.why, 140)}` : "."}`;
    case "review": return "Finished its review.";
    case "replicate": return {
      replicated: "A blind re-test on a new workload confirmed the saving.",
      conditional: "A blind re-test found the saving holds, except under some conditions.",
      contested: "A blind re-test did not reproduce the saving.",
      inconclusive: "The blind re-test could not decide either way.",
      unmeasured: "The blind re-test ran, but its replay never did: the API budget was spent or the run ended.",
    }[s.final as string] ?? "The blind re-test finished.";
    case "synthesize": return `Turned this round's evidence into ${nRecords} ${nRecords === 1 ? "record" : "records"}.`;
  }
}

export interface Now {
  /** The one-line answer to "is it running, and where is it". */
  sentence: string;
  tone: Tone | "dim";
  running: Session[];
}

export function nowAt(snap: Snapshot, t: number): Now {
  const started = snap.sessions.filter((s) => t >= s.start);
  const running = started.filter((s) => working(s, t));
  const phase = snap.run.phase;
  if (phase?.failed) return { sentence: phase.text, tone: "hot", running };
  if (!started.length) return { sentence: phase?.text ? `${phase.text}…` : "Waiting for the first session to start.", tone: "dim", running };
  const round = Math.max(...started.map((s) => s.round));
  const of = snap.run.maxRounds ? ` of ${snap.run.maxRounds}` : "";
  const lastEnd = snap.lastSessionEnd ?? Math.max(...snap.sessions.map((s) => s.end ?? 0));
  const finishedRun = snap.done && t >= lastEnd;
  // The run's length is its sessions', not the wrap-up spend that may trail them.
  if (finishedRun && snap.stopped) return { sentence: `Stopped in round ${round} after ${formatMinutes(lastEnd)}${snap.run.why ? `: ${snap.run.why}` : "."}`, tone: "hot", running };
  if (finishedRun) return { sentence: `Finished after ${round} ${round === 1 ? "round" : "rounds"} in ${formatMinutes(lastEnd)}.`, tone: "cold", running };
  if (snap.run.paused && !snap.done) return { sentence: pausedSentence(snap.run.paused), tone: "warm", running };
  const inLine = started.filter((s) => rawStatus(s, t) === "waiting").length;
  if (!running.length) return { sentence: inLine ? `Round ${round}${of}: ${plural(inLine, "check")} in line for the host.` : `Round ${round}${of}: between steps.`, tone: "dim", running };
  return { sentence: `Round ${round}${of} is running: ${running.length} ${running.length === 1 ? "session is" : "sessions are"} working.`, tone: "warm", running };
}

/** "Paused for the usage limit; resumes at 1:10 AM. The wait does not count against the time cap." */
export function pausedSentence(p: { until: number; reason: string }): string {
  const at = new Date(p.until * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  return `Paused for the ${p.reason}; resumes at ${at}. The wait does not count against the time cap.`;
}

/** What the title of a session is, for people: the question it worked on, or what its role does. */
export function titleOf(s: Session, status?: Status): string {
  if (s.question?.title) return headline(s.question.title);
  // A finished session is named by what it produced; one still working by what it does.
  if (s.role === "select" && sentCount(s) && status && status !== "running" && status !== "queued") return `Sent ${plural(sentCount(s) ?? 0, "question")}`;
  const finishedText = status && status !== "running" && status !== "queued" && s.text ? s.text : "";
  if (finishedText && !/^Ranked|^Connected this round/.test(finishedText)) return finishedText;
  return { explore: `Exploring (${s.who})`, select: "Choosing the next questions", execute: s.who, host: "Host check",
    review: "Review", replicate: "Blind re-test", synthesize: "Connecting the round's evidence" }[s.role];
}

/** The card's subtitle at t: attempts are counted only once they have started. */
export function whoAt(s: Session, t: number): string {
  const started = (s.attempts ?? []).filter((a) => a.start == null || a.start <= t).length;
  const base = s.who.replace(/, \d+ attempts$/, "");
  return started > 1 ? `${base}, attempt ${started}` : base;
}

/** The demo's scripted activity line: the same on the card and in the panel, as both pass the session time. */
export function demoLine(lines: readonly string[], s: Session, t: number): string {
  if (s.activityLog) return s.activityLog.find(e => e.at > t)?.text ?? "Recording the result";
  if (!lines.length) return "";
  const p = progress(s, t);
  const i = s.role === "host" && p !== null ? Math.min(lines.length - 1, Math.floor(p * lines.length))
    : (Math.floor(t / 2) + (hashCode(s.id) % 7)) % lines.length;
  return lines[i] ?? "";
}

const plural = (n: number, word: string): string => `${n} ${word}${n === 1 ? "" : "s"}`;

/** How many questions a selector sent, from its "Dispatched R1, R2" line. */
const sentCount = (s: Session): number | null => (s.text.startsWith("Dispatched ") ? s.text.slice(11).split(", ").length : null);

const hashCode = (id: string): number => [...id].reduce((a, c) => (a * 31 + c.charCodeAt(0)) >>> 0, 7);

