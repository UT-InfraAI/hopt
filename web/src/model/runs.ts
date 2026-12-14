import { ACTIVITY } from "./labels";
import { demoLine, nowAt, overviewAt, titleOf, totalsAt, type Tone, type VerifiedItem } from "./derive";
import type { Role, Snapshot } from "./types";

/** One run as `/api/runs` lists it: its folder name, start (epoch seconds), and snapshot or why there is none. */
export interface RunItem {
  id: string;
  /** The study arm (C is what `hopt watch` runs); null for a registered loop outside a study. */
  arm?: string | null;
  /** loop: the HOpt loop; stage: one plain agent session (discovery, arm A). */
  kind?: "loop" | "stage";
  startedAt: number;
  snapshot: Snapshot | null;
  error: string | null;
}

export type RunState = "setup" | "live" | "paused" | "finished" | "stopped" | "error";

export interface RunningLine { id: string; role: Role; title: string; activity: string }

/** What the dashboard shows of one run, at the run's own live position. */
export interface RunSummary {
  id: string;
  /** Shown beside the target when the study has more than one arm listed, or the arm is not C. */
  arm: string | null;
  kind: "loop" | "stage";
  /** Findings a one-session stage handed in; null for a loop, or before it answered. */
  findings: number | null;
  target: string;
  repoUrl: string;
  commit: string;
  startedAt: number;
  state: RunState;
  sentence: string;
  tone: Tone | "dim";
  round: number;
  maxRounds: number | null;
  minutes: number;
  maxHours: number | null;
  agentUsd: number;
  agentUnknown: boolean;
  apiUsd: number;
  apiCapUsd: number | null;
  ready: number;
  verified: number;
  rejected: number;
  /** Checks that could not run, and executors that stopped without a patch. */
  other: number;
  /** The largest saving among ready changes (negative is cheaper), or among verified ones when none is ready. */
  best: number | null;
  bestReady: boolean;
  running: RunningLine[];
  wins: VerifiedItem[];
}

/** The run's live position in minutes: a finished run sits at its end, a running one moves on from the snapshot. */
export function liveT(snap: Snapshot, nowMs: number): number {
  return snap.done ? snap.now : snap.now + Math.max(0, nowMs - snap.takenAt) / 60000;
}

/** The folder name's owner and repository, for a run whose snapshot could not be read. */
const targetOf = (id: string): string => id.replace(/-\d{8}-\d{6}$/, "").split("__").pop() ?? id;

export function summarize(item: RunItem, nowMs: number): RunSummary {
  const snap = item.snapshot;
  const stage = item.snapshot?.stage;
  const base = { id: item.id, arm: item.arm ?? stage?.name ?? null, kind: item.kind ?? (stage ? "stage" : "loop"), startedAt: item.startedAt,
    findings: item.snapshot?.stage?.findings ?? null };
  if (!snap) {
    return { ...base, target: targetOf(item.id), repoUrl: "", commit: "", state: "error", sentence: item.error ?? "The run could not be read.",
      tone: "hot", round: 0, maxRounds: null, minutes: 0, maxHours: null, agentUsd: 0, agentUnknown: false, apiUsd: 0, apiCapUsd: null,
      ready: 0, verified: 0, rejected: 0, other: 0, best: null, bestReady: false, running: [], wins: [] };
  }
  const t = liveT(snap, nowMs);
  const now = nowAt(snap, t);
  const totals = totalsAt(snap, t);
  const ov = overviewAt(snap, t);
  const started = snap.sessions.some((s) => t >= s.start);
  const state: RunState = snap.stopped || snap.run.phase?.failed ? "stopped" : snap.done ? "finished"
    : snap.run.paused ? "paused" : started ? "live" : "setup";
  const ready = ov.verified.filter((v) => v.replication === "replicated");
  const pool = (ready.length ? ready : ov.verified).map((v) => v.savingPct).filter((v): v is number => v != null);
  const lastEnd = snap.lastSessionEnd ?? Math.max(0, ...snap.sessions.map((s) => s.end ?? 0));
  return {
    ...base,
    target: snap.run.target || targetOf(item.id),
    repoUrl: snap.run.repoUrl,
    commit: snap.run.commit,
    state,
    sentence: now.sentence,
    tone: now.tone,
    round: started ? totals.round : 0,
    maxRounds: snap.run.maxRounds,
    minutes: snap.done ? lastEnd : t,
    maxHours: snap.run.maxHours ?? null,
    agentUsd: totals.agentUsd,
    agentUnknown: Boolean(snap.spend?.agentUnknown),
    apiUsd: totals.apiUsd,
    apiCapUsd: snap.run.apiCapUsd,
    ready: ov.ready,
    verified: ov.verified.length,
    rejected: ov.rejected.length,
    other: ov.unchecked.length + ov.stopped.length,
    best: pool.length ? Math.min(...pool) : null,
    bestReady: ready.length > 0,
    running: now.running.map((s) => ({
      id: s.id, role: s.role, title: titleOf(s, "running"),
      activity: s.activity ?? (snap.demo ? demoLine(ACTIVITY[s.role], s, t) : ""),
    })),
    wins: ov.verified,
  };
}

/** The arm label to show for each run: every arm but C, and C too when one of its study's other arms is listed. */
export function armLabels(items: { id: string; arm: string | null }[]): Map<string, string> {
  const ids = new Set(items.map((r) => r.id));
  const out = new Map<string, string>();
  for (const r of items) {
    if (!r.arm) continue;
    const study = r.arm === "C" ? r.id : r.id.slice(0, -(r.arm.length + 1));
    const siblings = items.some((o) => o.id !== r.id && (o.id === study || o.id.startsWith(`${study}.`)) && ids.has(o.id));
    if (r.arm !== "C" || siblings) out.set(r.id, r.arm === "discovery" ? "Discovery" : `Arm ${r.arm}`);
  }
  return out;
}

export interface Fleet {
  live: number;
  sessions: number;
  ready: number;
  agentUsd: number;
  agentUnknown: boolean;
  apiUsd: number;
}

export function fleetOf(runs: RunSummary[]): Fleet {
  return {
    live: runs.filter((r) => r.state === "live" || r.state === "setup" || r.state === "paused").length,
    sessions: runs.reduce((a, r) => a + r.running.length, 0),
    ready: runs.reduce((a, r) => a + r.ready, 0),
    agentUsd: runs.reduce((a, r) => a + r.agentUsd, 0),
    agentUnknown: runs.some((r) => r.agentUnknown),
    apiUsd: runs.reduce((a, r) => a + r.apiUsd, 0),
  };
}

export interface FleetWin extends VerifiedItem { runId: string; target: string }

/** Changes confirmed by a blind re-test across every run, the largest saving first. */
export function readyAcross(runs: RunSummary[]): FleetWin[] {
  return runs.flatMap((r) => r.wins.filter((v) => v.replication === "replicated").map((v) => ({ ...v, runId: r.id, target: r.target })))
    .sort((a, b) => (a.savingPct ?? 0) - (b.savingPct ?? 0));
}

export type RunFilter = "all" | "live" | "finished" | "stopped";

export function matches(r: RunSummary, filter: RunFilter): boolean {
  if (filter === "all") return true;
  if (filter === "live") return r.state === "live" || r.state === "setup" || r.state === "paused";
  if (filter === "stopped") return r.state === "stopped" || r.state === "error";
  return r.state === "finished";
}

/** "3h 12m ago", "2 days ago": when a run started. */
export function startedAgo(startedAt: number, nowMs: number): string {
  const m = Math.max(0, Math.floor((nowMs / 1000 - startedAt) / 60));
  if (m < 1) return "just now";
  if (m < 60) return `${m}m ago`;
  const h = Math.floor(m / 60);
  if (h < 48) return `${h}h ${String(m % 60).padStart(2, "0")}m ago`;
  return `${Math.floor(h / 24)} days ago`;
}
