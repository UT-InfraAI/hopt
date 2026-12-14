/**
 * Dev-only datasets for stress-testing the page (?data=worst|empty|one|huge). Every value is one a real loop
 * folder can produce: the long titles are real question summaries from the 2026-11-14 OpenCode C run, the
 * counts come from configurable explore.sessions / explore.executors, and the costs from a 24-hour Opus arm.
 */
import { buildDummyRun, type DummyRun } from "./dummy";
import type { Session, Snapshot, TranscriptEntry } from "./types";

const LONG_TITLES = [
  "Partition the monolithic instruction SystemPart into a stable prefix (core rules, AGENTS.md, skills index) and a volatile suffix (date, git status, open files) so the cached prefix survives workdir/date changes, and verify on a wide turn plus a workdir/date change while keeping the four-marker wire invariant",
  "Make the wide-tail anchor budget-aware of a declared instruction boundary, deciding explicitly whether the boundary or the anchor wins instead of letting the system pass silently starve the boundary",
  "valuesAt now reports why a boundary fold is unknown (before-epoch, missing-delta, compacted) instead of returning undefined",
];
const PATH_ARG = "read: /work/packages/paperkite/src/session/prompt/long-instructions-for-a-workspace-with-multiple-open-projects.txt";
const MINIFIED = JSON.stringify({ model: "claude-haiku-4-5", system: [{ type: "text", text: "x".repeat(40), cache_control: { type: "ephemeral" } }],
  messages: Array.from({ length: 30 }, (_, i) => ({ role: i % 2 ? "assistant" : "user", content: `turn-${i}-${"9f8e7d6c5b4a".repeat(4)}` })) });

const clone = <T,>(v: T): T => JSON.parse(JSON.stringify(v)) as T;

function withSessions(run: DummyRun, sessions: Session[], extra: Partial<Snapshot> = {}): DummyRun {
  return { snapshot: { ...run.snapshot, sessions, ...extra }, transcripts: run.transcripts };
}

/** Every field at its realistic worst, spread across sessions instead of stacked on one. */
export function worstCaseRun(): DummyRun {
  const run = clone(buildDummyRun(Date.now()));
  const s = run.snapshot;
  const byId = (id: string): Session | undefined => s.sessions.find((x) => x.id === id);
  s.run = { ...s.run, target: "anthropic-claude-agent-sdk-python", repoUrl: "https://github.com/anthropics/claude-agent-sdk-python",
    commit: "", agentModel: "claude-opus-5-5[1m]", maxRounds: 4, apiCapUsd: 10 };
  // Titles: the real 300-character summary, one unbreakable path, one with markup that must stay literal.
  s.sessions.forEach((x, i) => {
    if (!x.question) return;
    const t = LONG_TITLES[i % LONG_TITLES.length] ?? "";
    x.question.title = i % 5 === 0 ? "<script>alert(1)</script> **Fix** &amp; keep `cache_control`" : t;
    x.text = x.question.title;
  });
  // Counts and costs: a 24-hour Opus arm reports four-digit dollars, the API went over its cap.
  for (const id of ["r01-execute-A1", "r02-execute-B1"]) { const x = byId(id); if (x) { x.usageUsd = 1284.5; x.usageUnknown = true; } }
  for (const x of s.sessions) x.apiUsd *= 3.2;
  // A verified check whose measurement is missing, and one with no saving at all.
  const v1 = byId("r01-verify-A1"); if (v1?.question) { v1.question.savingPct = null; v1.question.mix = null; }
  const v2 = byId("r02-verify-B1"); if (v2?.question) v2.question.savingPct = -0;
  const h = byId("r03-verify-A2"); if (h) h.who = "Host check, 12 attempts";
  const r = byId("r01-replicate-A2"); if (r) { r.who = "Blind, 3 attempts"; r.final = "inconclusive"; }
  // Five executors in round 2 (explore.executors = 5): rows the layout must make room for.
  const r2 = s.sessions.filter((x) => x.round === 2 && x.role === "execute");
  const template = r2[0];
  if (template) {
    for (const row of [3, 4]) {
      const id = `r02-execute-B${row + 1}`;
      s.sessions.push({ ...clone(template), id, row, who: `Executor B${row + 1}`, produced: [] });
      s.edges.push({ id: `r02-select-A->${id}`, source: "r02-select-A", target: id }, { id: `${id}->r02-synthesize-B`, source: id, target: "r02-synthesize-B" });
      run.transcripts[id] = run.transcripts[template.id] ?? [];
    }
  }
  // Records: 600 characters, the server's cut-off.
  s.records.forEach((rec, i) => { if (i % 3 === 0) rec.text = `${LONG_TITLES[0] ?? ""} ${LONG_TITLES[1] ?? ""}`.slice(0, 600); });
  // Transcripts: an unbreakable path, a 4,000-character minified request body, literal markup.
  for (const [id, entries] of Object.entries(run.transcripts)) {
    entries.forEach((e, i) => {
      if (e.kind === "read") e.arg = PATH_ARG.slice(6);
      if (e.kind === "shell" && i % 2) e.output = MINIFIED.slice(0, 4000);
      if (e.kind === "text" && i % 3 === 0) e.text = "**Done.** See `<b>cache_control</b>` & the patch:\n```diff\n- markTail(req)\n+ markTail(req, 2)\n```";
    });
    if (id === "r04-execute-B2") run.transcripts[id] = [];
  }
  const live = byId("r04-execute-B1"); if (live) live.activity = PATH_ARG;
  return run;
}

/** A run that has been initialized but whose first session has not started yet. */
export function emptyRun(): DummyRun {
  const run = buildDummyRun(Date.now());
  return withSessions(run, [], { edges: [], records: [], now: 0 });
}

/** One of everything: a single researcher, selector, executor, check and replication, every count at 1. */
export function oneRun(): DummyRun {
  const run = clone(buildDummyRun(Date.now()));
  const keep = new Set(["r01-explore-s1", "r01-select-B", "r01-execute-A2", "r01-verify-A2", "r01-replicate-A2", "r01-synthesize-A"]);
  const sessions = run.snapshot.sessions.filter((s) => keep.has(s.id)).map((s) => ({ ...s, row: s.role === "explore" ? 0 : s.row }));
  const edges = run.snapshot.edges.filter((e) => keep.has(e.source) && keep.has(e.target)).concat({ id: "x", source: "r01-explore-s1", target: "r01-select-B" });
  const end = Math.max(...sessions.map((s) => s.end ?? 0));
  return withSessions(run, sessions, { edges: [...new Map(edges.map((e) => [e.id, e])).values()], now: end, done: true });
}

/** The realistic upper bound: 8 rounds of 5 executors, and a 24-hour session with 1,500 transcript entries. */
export function hugeRun(): DummyRun {
  const base = buildDummyRun(Date.now());
  const sessions: Session[] = [];
  const edges: Snapshot["edges"] = [];
  const transcripts: Record<string, TranscriptEntry[]> = {};
  const template = base.snapshot.sessions;
  const span = Math.max(...template.map((s) => s.end ?? 0)) + 5;
  for (let r = 0; r < 8; r++) {
    for (const s of template.filter((x) => x.round === (r % 4) + 1 && x.role !== "explore")) {
      const id = s.id.replace(/^r\d+/, `r${String(r + 1).padStart(2, "0")}`);
      const shift = (n: number | null): number | null => (n === null ? null : n - Math.min(...template.filter((x) => x.round === (r % 4) + 1).map((x) => x.start)) + r * (span / 4));
      const rows = s.role === "execute" || s.role === "host" || s.role === "replicate" ? [s.row, s.row + 3].filter((x) => x < 5) : [s.row];
      for (const row of rows) {
        const rid = row === s.row ? id : id.replace(/(\d)$/, String(row + 1));
        sessions.push({ ...s, id: rid, round: r + 1, row, start: shift(s.start) ?? 0, end: shift(s.end), produced: s.produced.slice(0, 2) });
        transcripts[rid] = base.transcripts[s.id] ?? [];
      }
    }
  }
  const ids = new Set(sessions.map((s) => s.id));
  for (const s of sessions) {
    const next = sessions.filter((x) => x.round === s.round && x.row === s.row && ["select", "execute", "host", "replicate", "synthesize"].indexOf(x.role) === ["select", "execute", "host", "replicate", "synthesize"].indexOf(s.role) + 1);
    for (const n of next) edges.push({ id: `${s.id}->${n.id}`, source: s.id, target: n.id });
  }
  const long: TranscriptEntry[] = Array.from({ length: 1500 }, (_, i) => ({
    kind: i % 3 ? "shell" : "read", at: (i / 1500) * 1440, head: "", arg: i % 3 ? `bun test packages/ai --filter case-${i}` : `packages/ai/src/file-${i}.ts`,
    text: "", output: `${i} pass\n0 fail`, usage: { input: "8.1k", output: 120, cacheRead: "141k", costUsd: "0.0015" },
  }));
  const first = sessions.find((s) => s.role === "execute");
  if (first) { first.end = first.start + 1440; transcripts[first.id] = long; }
  const records = Array.from({ length: 1284 }, (_, i) => ({ id: `R${i + 1}`, type: "observation" as const, text: `Observation ${i + 1}`, at: (i / 1284) * span * 2, by: first?.id ?? "" }));
  if (first) first.produced = records.slice(0, 400).map((r) => r.id);
  const now = Math.max(...sessions.map((s) => s.end ?? 0));
  return { snapshot: { ...base.snapshot, sessions, edges: edges.filter((e) => ids.has(e.source)), records, now, done: true,
    run: { ...base.snapshot.run, maxRounds: 8 } }, transcripts };
}

export const FIXTURES = { worst: worstCaseRun, empty: emptyRun, one: oneRun, huge: hugeRun } as const;
export type FixtureName = keyof typeof FIXTURES;
