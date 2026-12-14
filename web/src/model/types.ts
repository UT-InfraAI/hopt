/** Times are minutes since the session started. */

export type Role = "explore" | "select" | "execute" | "host" | "review" | "replicate" | "synthesize";
export type Kind = "agent" | "host";
/** unchecked: the host check itself could not run. unmeasured: a replication whose replay never ran (budget spent, run over). */
export type Final = "done" | "failed" | "verified" | "rejected" | "unchecked" | "replicated" | "contested" | "conditional" | "inconclusive" | "unmeasured" | "pending";
/** waiting: a host check or re-test between attempts; the host checks one package at a time. */
export type Status = "hidden" | "queued" | "running" | "waiting" | Final;
export type RecordType = "observation" | "question" | "hypothesis" | "variant" | "failure";

export interface HostCheck {
  label: string;
  /** null for checks after the one that failed. */
  ok: boolean | null;
}

/** Weighted input cost split into cache read, cache write and uncached, scaled so before totals 100. */
export interface CostSplit { read: number; write: number; miss: number }

export interface Question {
  title: string;
  outcome: "verified" | "rejected" | "failed";
  recordId: string | null;
  variantId: string | null;
  savingPct?: number | null;
  replication?: Final;
  pairs?: number | null;
  why?: string | null;
  checks?: HostCheck[];
  mix?: { before: CostSplit; after: CostSplit } | null;
  /** What the blind re-test measured on its own workload, by condition. */
  /** accepted: the re-test's own reviewer accepted it; otherwise `holds` is why it did not. */
  retest?: { savingPct: number; conditions: { name: string; savingPct: number }[]; holds: string; accepted?: boolean } | null;
}

export interface Attempt { variantId: string; status: string; why: string; folder?: string; start?: number | null; end?: number | null }

export interface Session {
  id: string;
  round: number;
  role: Role;
  /** Overrides the role's name on the card, e.g. "Submit" for a study's production session in the synthesis column. */
  label?: string;
  kind: Kind;
  who: string;
  text: string;
  question: Question | null;
  start: number;
  /** null while the session is still running and its end is not known. */
  end: number | null;
  open: boolean;
  final: Final;
  row: number;
  usageUsd: number;
  /** Part of the usage is a reservation for interrupted requests, not a reported cost. */
  usageUnknown?: boolean;
  apiUsd: number;
  produced: string[];
  read: string[];
  /** The latest tool call of a running session. */
  activity?: string | null;
  /** Simulated tool steps, synchronized with the session drawer. */
  activityLog?: { at: number; text: string }[];
  attempts?: Attempt[];
  /** The replication of this host check's change, when there is one. */
  replicaId?: string;
}

export interface Edge {
  id: string;
  source: string;
  target: string;
}

export interface EvidenceRecord {
  id: string;
  type: RecordType;
  text: string;
  at: number;
  by: string;
}

export type EntryKind = "task" | "text" | "shell" | "read" | "grep" | "edit" | "write" | "host" | "final";

export interface StepUsage {
  input: string;
  output: number;
  cacheRead: string;
  /** null when the stream does not report per-step cost (Claude stream-json). */
  costUsd: string | null;
}

export interface TranscriptEntry {
  kind: EntryKind;
  at: number;
  head: string;
  arg: string;
  text: string;
  output: string;
  usage: StepUsage | null;
  /** The time was not recorded and is spread over the session. */
  approx?: boolean;
}

export interface RunMeta {
  target: string;
  repoUrl: string;
  commit: string;
  agentModel: string;
  agentRoute: string;
  replayModels: string[];
  /** null when the folder does not record them. */
  maxRounds: number | null;
  apiCapUsd: number | null;
  /** Wall-clock cap in hours, when known. */
  maxHours?: number | null;
  why?: string;
  /** The setup step of a run started from a link (cloning, installing), or why it stopped. */
  phase?: { text: string; failed: boolean } | null;
  /** While its sessions wait out a usage limit: when they resume (epoch seconds) and why. The wait does not count
   * against the time cap. */
  paused?: { until: number; reason: string } | null;
}

export interface Snapshot {
  run: RunMeta;
  sessions: Session[];
  edges: Edge[];
  records: EvidenceRecord[];
  /** The live position of the run when the snapshot was taken. */
  now: number;
  /** Wall-clock milliseconds when `now` was true. */
  takenAt: number;
  /** The run has finished; nothing more will happen. */
  done: boolean;
  /** It ended without finishing: stopped by the user, crashed, or went silent. */
  stopped?: boolean;
  /** Cumulative spend over time in minutes; the API series comes from the meter's ledger, null when there is none. */
  spend?: {
    /** Finished sessions only; open ones add what they report so far. */
    agent: [number, number][];
    api: [number, number][] | null;
    apiInChecks?: number;
    /** Paid calls after the last session ended (wrap-up, retries), folded into its end. */
    apiLate?: { usd: number; minutes: number } | null;
    agentUnknown: boolean;
  };
  /** When the last session ended; a finished run may keep spending after it (wrap-up, retries). */
  lastSessionEnd?: number;
  /** A made-up run: its sessions may show scripted activity lines. */
  demo?: boolean;
  /** A study stage that is one plain agent session (discovery, arm A), not a loop. */
  stage?: { name: string; label: string; findings: number | null; capBound: boolean };
}
